"""Private operator review of bank refunds and reversal claims."""
import html
import json
import time
from datetime import datetime, timezone

import database
import refund_service as refunds
import v52_router
from confirmation_service import create_confirmation
from crypto_store import decrypt_secret, encrypt_secret
from finance_workflows import _private
from finance_manager import financial_order_code, financial_order_label, refund_state_label
from checkout_ui import reference_copy_row
from ui_v52 import render_page, button


def _target(conn,token,kind):
    row=conn.execute("SELECT * FROM financial_review_targets WHERE token=? AND kind=?",(token,kind)).fetchone()
    if row is None:
        raise ValueError("پروندهٔ بررسی یافت نشد.")
    return dict(row)


def _case_time(value):
    if type(value) is int:
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return "زمان ثبت نشده"


def append_cases(conn,lines,rows,page):
    offset=page*10
    requests=conn.execute("SELECT * FROM refund_requests ORDER BY created_at DESC,refund_id DESC LIMIT 10 OFFSET ?",(offset,)).fetchall()
    claims=conn.execute("SELECT * FROM scheduled_jobs WHERE kind='financial_debt_claim' ORDER BY due_at DESC,job_key DESC LIMIT 10 OFFSET ?",(offset,)).fetchall()
    lines.append("\nدرخواست‌های عودت و وضعیت واقعی آن‌ها")
    for index, request in enumerate(requests, offset + 1):
        token = refunds.review_target(conn, "refund", request["refund_id"])["token"]
        code = financial_order_code(conn, request["order_id"])
        lines.append(f"• پرونده {index} | {financial_order_label(code)} | {request['amount_toman']:,} تومان | "
                     f"{refund_state_label(request['state'])} | {_case_time(request['created_at'])}")
        rows.append([button(f"عودت {index} · {code or 'جزئیات'}", "v52:rf:" + token)])
    lines.append("\nمطالبه‌های برگشت مالی")
    for index, claim in enumerate(claims, offset + 1):
        data = json.loads(claim["result_json"])
        token = refunds.review_target(conn, "claim", claim["job_key"])["token"]
        code = financial_order_code(conn, data.get("order_id"))
        lines.append(f"• مطالبه {index} | {financial_order_label(code)} | {data['amount_toman']:,} تومان | "
                     f"{refund_state_label(claim['state'])} | {_case_time(claim['due_at'])}")
        rows.append([button(f"مطالبه {index} · {code or 'جزئیات'}", "v52:claim:" + token)])
    count=conn.execute("SELECT COUNT(*) FROM refund_requests").fetchone()[0]
    claim_count=conn.execute("SELECT COUNT(*) FROM scheduled_jobs WHERE kind='financial_debt_claim'").fetchone()[0]
    navigation=[]
    if page>0:
        navigation.append(button("صفحهٔ قبل",f"v52:refundpage:{page-1}"))
    if offset+10<max(count,claim_count):
        navigation.append(button("صفحهٔ بعد",f"v52:refundpage:{page+1}"))
    if navigation:
        rows.append(navigation)


def detail(ctx, *, token=None, refund_id=None):
    _private(ctx,root=True)
    with database.get_db() as conn:
        if token:
            refund_id=_target(conn,token,"refund")["resource_key"]
        row=conn.execute("SELECT * FROM refund_requests WHERE refund_id=?",(refund_id,)).fetchone()
        if row is None:
            raise ValueError("درخواست عودت یافت نشد.")
        token=refunds.review_target(conn,"refund",refund_id)["token"]
        bank=json.loads(decrypt_secret(row["bank_details_cipher"],"hstagent/columns/v1"))
        hold=conn.execute("SELECT state FROM wallet_refund_holds WHERE hold_key=?",(row["wallet_hold_key"],)).fetchone()
        code = financial_order_code(conn, row["order_id"])
    text=(f"سفارش: {financial_order_label(code)}\nزمان پرونده: {_case_time(row['created_at'])}\n"
          f"مبلغ {row['amount_toman']:,} تومان\nوضعیت {refund_state_label(row['state'])}\n"
          f"وضعیت مبلغ محفوظ: {refund_state_label(hold[0] if hold else 'missing')}\n"
          f"مقصد <code>{html.escape(bank['destination'])}</code>\n"
          "پرداخت بانکی بیرون از بات انجام می‌شود؛ اینجا فقط نتیجهٔ مستند را ثبت کنید.")
    rows=[]
    if row["state"] in {"processing","unknown"}:
        for decision,label in (("settled","ثبت پرداخت قطعی"),("rejected","رد قطعی"),("unknown","ثبت نتیجهٔ نامعین")):
            rows.append([button(label,f"v52:rfdec:{token}:{decision}")])
    elif row["state"]=="rejected":
        rows.append([button("اصلاح مقصد و درخواست دوباره","v52:rfreopen:"+token)])
    if copy := reference_copy_row("کپی کد خرید", code):
        rows.append(copy)
    return render_page("بررسی عودت وجه",text,persona="admin",rows=rows,parent_callback="v52:refunds")


def claim_detail(ctx,token):
    _private(ctx,root=True)
    with database.get_db() as conn:
        meta=_target(conn,token,"claim")
        job=conn.execute("SELECT * FROM scheduled_jobs WHERE job_key=? AND kind='financial_debt_claim'",(meta["resource_key"],)).fetchone()
        if job is None:
            raise ValueError("مطالبه یافت نشد.")
        data=json.loads(job["result_json"])
        code = financial_order_code(conn, data.get("order_id"))
    rows=[]
    if job["state"]=="operator_review":
        rows=[[button("وصول از ماندهٔ آزاد",f"v52:claimdec:{token}:collect")],
              [button("بستن مستند بدون وصول",f"v52:claimdec:{token}:waive")]]
    if copy := reference_copy_row("کپی کد خرید", code):
        rows.append(copy)
    return render_page("مطالبهٔ برگشت مالی", f"سفارش: {financial_order_label(code)}\n"
        f"ماندهٔ مطالبه {data['amount_toman']:,} تومان\nوضعیت {refund_state_label(job['state'])}\n"
        "وصول فقط از ماندهٔ آزاد همان کیف پول انجام می‌شود. بستن بدون وصول، سند برداشت نمی‌سازد.",
        persona="admin",rows=rows,parent_callback="v52:refunds")


def begin(ctx,token,decision,*,kind="refund"):
    _private(ctx,root=True)
    with database.get_db() as conn:
        meta=_target(conn,token,kind)
        if kind=="refund":
            row=conn.execute("SELECT state FROM refund_requests WHERE refund_id=?",(meta["resource_key"],)).fetchone()
            if row is None or row[0] not in {"processing","unknown"} or decision not in {"settled","rejected","unknown"}:
                raise ValueError("درخواست منتظر تصمیم بانکی نیست.")
        elif decision not in {"collect","waive"}:
            raise ValueError("تصمیم مطالبه معتبر نیست.")
    v52_router.DEFAULT_FSM.set(ctx,"refund_review",payload={"token":token,"kind":kind,"decision":decision,"revision":meta["revision"]},
                              parent_callback="v52:refunds",now=int(time.time()))
    prompt=("مرجع مدرک بانکی و شرح بررسی را وارد کنید. برای نتیجهٔ نامعینِ بدون مرجع، خط تیره بنویسید.\n"
            "<code>مرجع مدرک | شرح بررسی</code>\nبرای رفع UNKNOWN، مدرک تازه و تأیید تازه لازم است."
            if kind=="refund" else "شرح مستند تصمیم را وارد کنید؛ تأیید جداگانه در مرحلهٔ بعد انجام می‌شود.")
    return render_page("ثبت مدرک تصمیم",prompt,persona="admin",page_kind="form",parent_callback="v52:refunds")


def preview(ctx,payload,text):
    _private(ctx,root=True)
    kind,decision=payload["kind"],payload["decision"]
    if kind=="refund":
        parts=[part.strip() for part in text.split("|",1)]
        if len(parts)!=2:
            raise ValueError("مرجع مدرک و شرح را با | جدا کنید.")
        reference=None if parts[0]=="-" else parts[0]
        note=parts[1]
    else:
        note=text.strip()
        reference=None
    if not 8<=len(note)<=1000 or (reference is not None and not 1<=len(reference)<=256):
        raise ValueError("شرح ۸ تا ۱۰۰۰ نویسه و مرجع معتبر لازم است.")
    now=int(time.time())
    with database.get_db() as conn,refunds._atomic(conn):
        meta=_target(conn,payload["token"],kind)
        if meta["revision"]!=payload["revision"]:
            raise ValueError("نسخهٔ پرونده تغییر کرده است؛ جزئیات را دوباره باز کنید.")
        if kind=="refund":
            row=conn.execute("SELECT * FROM refund_requests WHERE refund_id=?",(meta["resource_key"],)).fetchone()
            if row is None or row["state"] not in {"processing","unknown"}:
                raise ValueError("وضعیت درخواست تغییر کرده است.")
            if (decision=="settled" or (row["state"]=="unknown" and decision=="rejected")) and not reference:
                raise ValueError("این تصمیم به مرجع مدرک قطعی بانک نیاز دارد.")
            bank=json.loads(decrypt_secret(row["bank_details_cipher"],"hstagent/columns/v1"))
            data=refunds.decision_data(decision,note,reference,bank["destination"] if decision=="settled" else None,
                                      row["amount_toman"] if decision=="settled" else None)
            action,target_type="refund.finalize","refund_request"
            description=f"مبلغ پرونده {row['amount_toman']:,} تومان"
        else:
            data={"decision":decision,"review_note":note}
            action,target_type="reversal_claim.resolve","financial_debt_claim"
            description="وصول از همان کیف پول" if decision=="collect" else "بستن مطالبه بدون سند برداشت"
        nonce=create_confirmation(conn,actor_tg_id=ctx["actor_tg_id"],bot_id=ctx["bot_id"],action=action,
            target_type=target_type,target_id=meta["resource_key"],expected_revision=meta["revision"],payload=refunds.decision_payload(data),now=now)["nonce"]
        sealed={"kind":kind,"resource_key":meta["resource_key"],"data":data}
        conn.execute("INSERT INTO refund_review_drafts(nonce,evidence_cipher) VALUES(?,?)",(nonce,encrypt_secret(json.dumps(sealed,ensure_ascii=False),"hstagent/columns/v1")))
    v52_router.DEFAULT_FSM.clear(ctx)
    return render_page("تأیید نهایی تصمیم",f"{description}\nتصمیم {decision}\nمرجع {html.escape(reference or '—')}\nشرح {html.escape(note)}\n"
        "با تأیید، نتیجهٔ ثبت‌شده در دفتر و وضعیت مبلغ مسدود اعمال می‌شود؛ انتقال بانکی خودکار انجام نمی‌شود.",
        persona="admin",page_kind="preview",rows=[[button("تأیید تصمیم مستند","v52:rfok:"+nonce)]],parent_callback="v52:refunds")


def confirm(ctx,nonce):
    _private(ctx,root=True)
    with database.get_db() as conn,refunds._atomic(conn):
        confirmation=conn.execute("SELECT * FROM action_confirmations WHERE nonce=? AND actor_tg_id=? AND bot_id=?",(nonce,ctx["actor_tg_id"],ctx["bot_id"])).fetchone()
        draft=conn.execute("SELECT evidence_cipher FROM refund_review_drafts WHERE nonce=?",(nonce,)).fetchone()
        if confirmation is None or draft is None:
            raise PermissionError("تأیید به همین مدیر و بات متصل نیست.")
        sealed=json.loads(decrypt_secret(draft[0],"hstagent/columns/v1"))
        if sealed["kind"]=="refund":
            result=refunds.finalize_bank_refund(conn,refund_id=sealed["resource_key"],reviewer_tg_id=ctx["actor_tg_id"],
                bot_id=ctx["bot_id"],nonce=nonce,now=int(time.time()),**sealed["data"])
        else:
            from reversal_review import resolve_claim
            result=resolve_claim(conn,job_key=sealed["resource_key"],actor_id=ctx["actor_tg_id"],bot_id=ctx["bot_id"],
                nonce=nonce,now=int(time.time()),**sealed["data"])
    return render_page("نتیجهٔ بررسی",f"وضعیت ثبت‌شده {refund_state_label(result['state'])}\n"+("این تصمیم قبلاً ثبت شده بود." if result.get("replayed") else "تصمیم و حسابرسی با هم ثبت شدند."),
                       persona="admin",page_kind="result",parent_callback="v52:refunds")


def begin_reopen(ctx,token):
    _private(ctx,root=True)
    with database.get_db() as conn:
        meta=_target(conn,token,"refund")
        row=conn.execute("SELECT state FROM refund_requests WHERE refund_id=?",(meta["resource_key"],)).fetchone()
        if row is None or row[0]!="rejected":
            raise ValueError("فقط درخواست ردشده قابل بازگشایی است.")
    v52_router.DEFAULT_FSM.set(ctx,"refund_reopen",payload=meta,parent_callback="v52:refunds",now=int(time.time()))
    return render_page("اصلاح درخواست ردشده","مبلغ و مقصد اصلاح‌شده را وارد کنید.\n<code>مبلغ | مقصد</code>\nمبلغ پس از ثبت دوباره مسدود می‌شود؛ پرداخت بانکی هنوز انجام نشده است.",
                       persona="admin",page_kind="form",parent_callback="v52:refunds")


def reopen(ctx,payload,text):
    _private(ctx,root=True)
    parts=[part.strip() for part in text.split("|",1)]
    if len(parts)!=2 or not parts[1] or len(parts[1])>120:
        raise ValueError("مبلغ و مقصد معتبر لازم است.")
    amount=int(parts[0].replace(",", "").replace("٬", ""))
    with database.get_db() as conn:
        meta=_target(conn,payload["token"],"refund")
        row=conn.execute("SELECT * FROM refund_requests WHERE refund_id=?",(meta["resource_key"],)).fetchone()
        if row is None:
            raise ValueError("درخواست یافت نشد.")
        refunds.request_bank_refund(conn,refund_id=row["refund_id"],merchant_key=row["merchant_key"],user_tg_id=row["user_tg_id"],
            requester_tg_id=ctx["actor_tg_id"],amount_toman=amount,bank_details={"destination":parts[1]},now=int(time.time()),
            order_id=row["order_id"],reopen_rejected=True,expected_revision=payload["revision"])
    return detail(ctx,token=payload["token"])
