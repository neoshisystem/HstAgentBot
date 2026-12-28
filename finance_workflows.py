"""Private financial entry points with durable, scoped confirmation data."""
import json
import time
import uuid

import config
import database
import v52_router
from confirmation_service import create_confirmation
from finance_manager import financial_order_code, financial_order_label
from checkout_ui import reference_copy_row
from order_service import _atomic
from settlement_service import edge_snapshot
from ui_v52 import render_page, button


def _private(ctx, *, root=False):
    actor, bot = ctx.get("actor_tg_id"), ctx.get("bot_id")
    if ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor:
        raise PermissionError("این گردش فقط در گفت‌وگوی خصوصی مجاز است.")
    if root and actor != config.ADMIN_TELEGRAM_ID:
        raise PermissionError("این تصمیم فقط برای مدیر کل مجاز است.")
    with database.get_db() as conn:
        row = conn.execute("SELECT is_primary,rep_id FROM bot_registry WHERE bot_id=? AND status='active'", (bot,)).fetchone()
    if row is None:
        raise PermissionError("هویت بات فعال معتبر نیست.")
    return row


def settlement_page(ctx, edge_id):
    bot = _private(ctx)
    with database.get_db() as conn:
        edge = edge_snapshot(conn, edge_id)
        owner = conn.execute("SELECT telegram_id FROM representatives WHERE id=?", (edge["child_rep_id"],)).fetchone()
        root = ctx["actor_tg_id"] == config.ADMIN_TELEGRAM_ID
        if not root and (owner is None or owner[0] != ctx["actor_tg_id"] or (not bot[0] and bot[1] != edge["child_rep_id"])):
            raise PermissionError("یال مالی خارج از دامنهٔ شماست.")
        if edge["debt_toman"] <= 0:
            return render_page("تسویهٔ نمایندگی", "این یال بدهی قابل تسویه ندارد.", parent_callback="v52:home:rep")
        if root:
            callback = f"v52:edgepay:{edge_id}"
            title = "ثبت واریزی تأییدشده"
        else:
            from quote_service import create_quote, _bot_context
            quote = create_quote(conn, actor_tg_id=ctx["actor_tg_id"], bot_id=ctx["bot_id"],
                merchant_key=_bot_context(conn, ctx["bot_id"])["merchant_key"], purpose="rep_settlement",
                amount_toman=edge["debt_toman"], spec={"settlement":{"edge_id":edge_id}},
                price_edges=[], now=int(time.time()))
            callback, title = "v52:order:"+quote["quote_id"], "پرداخت بدهی و ثبت رسید"
    return render_page("پیش‌نمایش تسویهٔ نمایندگی",
        f"یال {edge_id}\nبدهی همین رابطهٔ مالی {edge['debt_toman']:,} تومان\n"
        "واریزی فقط پس از تأیید به همین رابطهٔ مالی منظور می‌شود؛ اگر بدهی تا زمان تأیید کمتر شده باشد، مازاد به کیف پول شما نزد همین فروشنده برمی‌گردد.",
        persona="admin" if root else "rep", page_kind="preview",
        parent_callback="v52:finance" if root else "v52:home:rep", rows=[[button(title, callback)]])


def manual_seed(ctx, edge_id):
    _private(ctx, root=True)
    with database.get_db() as conn:
        edge = edge_snapshot(conn, edge_id)
        rep = conn.execute("SELECT rep_code,name FROM representatives WHERE id=?", (edge["child_rep_id"],)).fetchone()
    return {"edge_id":edge_id, "rep_code":rep[0], "rep_name":rep[1],
            "current_debt":edge["debt_toman"], "settlement_key":"manual-settlement:"+uuid.uuid4().hex}


def _extra_order(conn, ctx, order_id):
    row = conn.execute("SELECT * FROM payment_orders WHERE order_id=? AND bot_id=?", (order_id, ctx["bot_id"])).fetchone()
    if row is None or row["status"] not in {"accepted", "completed"}:
        raise ValueError("سفارش پذیرفته‌شدهٔ همین بات لازم است.")
    return row


def begin_additional(ctx, order_id):
    _private(ctx, root=True)
    with database.get_db() as conn:
        _extra_order(conn, ctx, order_id)
        code = financial_order_code(conn, order_id)
    v52_router.DEFAULT_FSM.set(ctx, "additional_payment", payload={"order_id":order_id},
                              parent_callback="v52:finance", now=int(time.time()))
    return render_page("ثبت واریز تکمیلی",
        f"سفارش: {financial_order_label(code)}\n"
        "پس از تطبیق با بانک، مبلغ واقعی، مرجع بانکی، شمارهٔ کارت یا شبای مقصد و شرح مدرک را وارد کنید.\n"
        "<code>مبلغ | مرجع بانکی | مقصد | شرح مدرک</code>\n"
        "این مبلغ به کیف پول مشتری نزد همان فروشنده می‌رود و تحویل سفارش دوباره اجرا نمی‌شود.",
        persona="admin", page_kind="form", parent_callback="v52:finance")


def preview_additional(ctx, order_id, text):
    _private(ctx, root=True)
    parts = [part.strip() for part in text.split("|", 3)]
    if len(parts) != 4:
        raise ValueError("هر چهار بخشِ مبلغ، مرجع، مقصد و شرح لازم است.")
    amount = int(parts[0].replace(",", "").replace("٬", ""))
    payment = dict(amount_toman=amount, external_payment_key=parts[1], destination=parts[2], evidence_note=parts[3])
    if amount <= 0 or not 1 <= len(parts[1]) <= 256 or not 1 <= len(parts[2]) <= 100 or not 8 <= len(parts[3]) <= 500:
        raise ValueError("مبلغ مثبت، مرجع، مقصد و شرح بانکی معتبر لازم است.")
    now = int(time.time())
    with database.get_db() as conn, _atomic(conn):
        order = _extra_order(conn, ctx, order_id)
        code = financial_order_code(conn, order_id)
        # Validate the immutable destination before offering a confirmation.
        attempt = conn.execute("SELECT evidence_cipher FROM payment_attempts WHERE order_id=? AND merchant_key=? AND state='succeeded' "
                               "AND assigned_card_id IS NOT NULL ORDER BY verified_at DESC,created_at DESC LIMIT 1", (order_id,order["merchant_key"])).fetchone()
        from crypto_store import decrypt_secret
        snapshot = json.loads(decrypt_secret(attempt[0], "hstagent/columns/v1")) if attempt else {}
        if parts[2] not in {snapshot.get("card_number"), snapshot.get("sheba")}:
            raise ValueError("مقصد با کارت تثبیت‌شدهٔ سفارش مطابقت ندارد.")
        from payment_service import additional_confirmation_payload
        nonce = create_confirmation(conn, actor_tg_id=ctx["actor_tg_id"], bot_id=ctx["bot_id"],
            action="payment.additional_received", target_type="payment_order", target_id=order_id,
            expected_revision=order["revision"], payload=additional_confirmation_payload(payment), now=now)["nonce"]
        from crypto_store import encrypt_secret
        conn.execute("INSERT INTO additional_payment_drafts(nonce,evidence_cipher) VALUES(?,?)",
                     (nonce,encrypt_secret(json.dumps(payment,ensure_ascii=False,sort_keys=True),"hstagent/columns/v1")))
    v52_router.DEFAULT_FSM.clear(ctx)
    import html
    rows = [[button("تأیید و ثبت واریز", "v52:extraok:" + nonce)]]
    if copy := reference_copy_row("کپی کد خرید", code):
        rows.append(copy)
    return render_page("تأیید واریز تکمیلی",
        f"سفارش: {financial_order_label(code)}\nمبلغ {amount:,} تومان\nمرجع {html.escape(parts[1])}\n"
        f"مقصد با پایان {html.escape(parts[2][-4:])}\nشرح {html.escape(parts[3])}\n"
        "مبلغ فقط به کیف پول همان مشتری و فروشنده اضافه می‌شود.",
        persona="admin", page_kind="preview", parent_callback="v52:finance",
        rows=rows)


def confirm_additional(ctx, nonce):
    _private(ctx, root=True)
    with database.get_db() as conn:
        row = conn.execute("SELECT * FROM action_confirmations WHERE nonce=? AND actor_tg_id=? AND bot_id=? "
                           "AND action='payment.additional_received'", (nonce, ctx["actor_tg_id"], ctx["bot_id"])).fetchone()
        if row is None:
            raise PermissionError("تأیید متعلق به این مدیر و بات نیست.")
        evidence = conn.execute("SELECT evidence_cipher FROM additional_payment_drafts WHERE nonce=?",(nonce,)).fetchone()
        if evidence is None:
            raise ValueError("مدرک تأیید یافت نشد؛ پیش‌نمایش را دوباره بسازید.")
        from crypto_store import decrypt_secret
        payment = json.loads(decrypt_secret(evidence[0],"hstagent/columns/v1"))
        from payment_service import handle_additional_received_payment
        result = handle_additional_received_payment(conn, order_id=row["target_id"],
            reviewer_tg_id=ctx["actor_tg_id"], bot_id=ctx["bot_id"], nonce=nonce,
            now=int(time.time()), **payment)
    return render_page("نتیجهٔ واریز تکمیلی", "واریز قبلاً ثبت شده است." if result.get("replayed") else "واریز ثبت و کیف پول همان فروشنده شارژ شد.",
                       persona="admin", page_kind="result", parent_callback="v52:finance")
