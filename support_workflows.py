"""Shared private support entry, scoped queue pages and attachment access."""
import asyncio
import time

import abuse_service
import database
import support_service as support
from ui_v52 import button, render_page

PAGE_SIZE = 12


def queue_page(ctx, *, group="all", page=1, abuse=False):
    if abuse and not support._is_root(ctx):
        raise PermissionError("گزارش تخلف فقط در اختیار مدیریت کل است.")
    actor = support._actor_id(ctx)
    with database.get_db() as conn:
        conn.execute("BEGIN")
        clauses = ["ticket_type='abuse_report'" if abuse else "ticket_type<>'abuse_report'"]
        params = []
        if not support._is_root(ctx):
            reps = sorted(support._rep_ids_for_actor(conn, actor, support._value(ctx, "rep_id")))
            scope = ["sender_tg_id=?"]
            params.append(actor)
            if reps:
                scope.append("assigned_key IN (" + ",".join("?" for _ in reps) + ")")
                params.extend(f"rep:{rep}" for rep in reps)
            clauses.append("(" + " OR ".join(scope) + ")")
        if not abuse and group != "all":
            import ticket_status_service
            codes = ticket_status_service.group_codes(conn, group) or support._TICKET_STATUS_GROUPS.get(group)
            if not codes:
                raise support.SupportError("گروه صف معتبر نیست.")
            clauses.append("status IN (" + ",".join("?" for _ in codes) + ")")
            params.extend(codes)
        where = " AND ".join(clauses)
        total = conn.execute("SELECT COUNT(*) FROM support_tickets WHERE " + where, params).fetchone()[0]
        pages = max(1, (total + PAGE_SIZE-1)//PAGE_SIZE)
        number = max(1, min(int(page), pages))
        rows = conn.execute("SELECT ticket_id,sender_tg_id,status,ticket_type,created_at FROM support_tickets WHERE "
                            + where + " ORDER BY created_at DESC,ticket_id LIMIT ? OFFSET ?",
                            (*params, PAGE_SIZE, (number-1)*PAGE_SIZE)).fetchall()
        return [dict(row) for row in rows], total, number, pages


def navigation(prefix, page, pages):
    rows = []
    if page > 1:
        rows.append(button("قبلی", f"{prefix}:{page-1}"))
    if page < pages:
        rows.append(button("بعدی", f"{prefix}:{page+1}"))
    return [rows] if rows else []


def abuse_queue(ctx, *, page=1):
    reports, total, page, pages = queue_page(ctx, page=page, abuse=True)
    import profile_360
    rows = [[button(str(item["ticket_id"]), "v52:abuse:view:"+item["ticket_id"]),
             button("👤 پروفایل", profile_360.profile_callback("view", item["sender_tg_id"], "abuse", item["ticket_id"]))]
            for item in reports]
    rows += navigation("v52:abuse:list", page, pages)
    return render_page("گزارش‌های تخلف", f"تعداد: {total}\nصفحهٔ {page} از {pages}",
                       persona="admin", rows=rows, parent_callback="v52:home:admin")


def attachment(ctx, message_id):
    with database.get_db() as conn:
        row = conn.execute("SELECT ticket_id FROM support_messages WHERE id=?", (int(message_id),)).fetchone()
        if row is None:
            raise support.SupportError("پیوست در دسترس نیست.")
        ticket = conn.execute("SELECT ticket_type FROM support_tickets WHERE ticket_id=?", (row[0],)).fetchone()
    if ticket[0] == "abuse_report":
        if not support._is_root(ctx):
            raise PermissionError("پیوست گزارش تخلف فقط برای مدیریت کل است.")
        messages = abuse_service.list_abuse_messages(ctx, row[0])
    else:
        messages = support.list_ticket_messages(ctx, row[0])
    item = next((item for item in messages if item["id"] == int(message_id)), None)
    if item is None or not item.get("attachment_file_id") or item.get("attachment_bot_id") != support._bot_id(ctx):
        raise support.SupportError("این پیوست در این بات قابل ارسال نیست؛ از بات مبدأ یا بارگذاری دوباره استفاده کنید.")
    return item["attachment_file_id"]


def attachment_rows(messages):
    return [[button("📎 پیوست پیام " + str(item["id"]), "v52:ticketfile:"+str(item["id"]))]
            for item in messages if item.get("attachment_file_id") or item.get("attachment_reupload_required")]


async def observation(ctx, account_id):
    from access_service import authorize_account
    if not authorize_account(ctx, account_id, "view_stats"):
        raise PermissionError("دسترسی به حساب مجاز نیست.")
    with database.get_db() as conn:
        support.require_service_context(conn, ctx, account_id)
        account = conn.execute("SELECT panel_id,email,account_code FROM accounts WHERE id=? AND deleted_at IS NULL", (account_id,)).fetchone()
    if account is None:
        raise support.SupportError("حساب در دسترس نیست.")
    result = {"available": False, "panel_id": account[0], "account_code": account[2]}
    try:
        from server_integrations import load_integration
        import runtime_workers
        adapter = await runtime_workers.run_in_thread(load_integration("xui_manager").get_panel_adapter, account[0])
        lookup = await asyncio.wait_for(adapter.get_client(account[1]), timeout=12)
        if lookup.state != "found" or lookup.client is None:
            return result
        client = lookup.client
        result.update(available=True, app=client.client_app, last_seen=client.last_connected_at,
                      enabled=client.enabled, quota_mode=client.quota_mode, quota_bytes=client.quota_bytes,
                      used_bytes=client.used_bytes, time_mode=client.time_mode, expires_at=client.expires_at)
    except Exception:
        # No exception text, raw panel response or credential enters the snapshot.
        pass
    return result


def begin_purchase(ctx, page, *, order_id=None, receipt_id=None, sale=False):
    import checkout_ui
    import support_ui
    import v52_router

    with database.get_db() as conn:
        conn.execute("BEGIN")
        if sale:
            confirmed_order, description = checkout_ui.sale_support_context(conn, ctx, order_id)
        else:
            confirmed_order, description = checkout_ui.purchase_support_context(
                conn, ctx, order_id=order_id, receipt_id=receipt_id,
            )
    desk = "salesorders" if sale else "orders"
    parent = f"v52:{desk}:{page}:{confirmed_order}"
    purchase = {"order_id": confirmed_order if sale else order_id, "receipt_id": receipt_id}
    if sale:
        purchase["sale"] = True
    v52_router.DEFAULT_FSM.set(
        ctx, "support_ticket_body",
        payload={"kind": "purchase", "purchase": purchase, "parent": parent, "page": page},
        parent_callback=parent, now=int(time.time()),
    )
    instruction = "شرح مشکل یا تصویر را در همین گفت‌وگو بفرستید."
    if sale:
        instruction += "\nبرای ثبت بدون متن، «بدون توضیح» را بفرستید. برای خروج، «لغو» یا بازگشت را بزنید."
    return render_page(
        "پشتیبانی فروش" if sale else "پشتیبانی خرید", description + "\n\n" + instruction,
        persona=support_ui._persona(ctx), page_kind="form", parent_callback=parent,
    )


async def submit(ctx, state, payload, *, body="", file_id=None):
    """Persist photo or text through the same authorized service path."""
    if support._value(ctx, "chat_type", "private") != "private":
        raise PermissionError("پشتیبانی را در گفتگوی خصوصی ادامه دهید.")
    import support_ui
    import runtime_workers
    if state == "support_reply":
        service = abuse_service if payload.get("kind") == "abuse" else support
        reply = service.reply_abuse_report if payload.get("kind") == "abuse" else service.reply_ticket
        result = await runtime_workers.run_in_thread(lambda: reply(
            ctx, str(payload["ticket_id"]), body, visibility="customer",
            attachment_file_id=file_id, attachment_bot_id=support._bot_id(ctx)))
        parent = ("v52:abuse:view:" if payload.get("kind") == "abuse" else "v52:ticket:") + str(payload["ticket_id"])
        return render_page("پاسخ ثبت شد", f"شناسه پیام: {result['message_id']}",
                           persona=support_ui._persona(ctx), parent_callback=parent)
    if payload.get("kind") == "purchase":
        purchase = payload["purchase"]
        if purchase.get("sale") is True and file_id is None:
            if str(body).strip() == "لغو":
                from checkout_ui import audience_order_detail

                return audience_order_detail(ctx, purchase["order_id"], payload["page"])
            if str(body).strip() == "بدون توضیح":
                body = ""
        return await runtime_workers.run_in_thread(lambda: support_ui.begin_ticket(
            ctx, 0, body=body, attachment_file_id=file_id, ticket_type="finance", submit=True,
            parent_callback=payload["parent"], purchase=payload["purchase"],
        ))
    if payload.get("kind") == "abuse":
        return await runtime_workers.run_in_thread(lambda: support_ui.begin_abuse(
            ctx, body, attachment_file_id=file_id, parent_callback="v52:tickets"))
    aid = int(payload.get("account_id", 0))
    live = await observation(ctx, aid) if aid else None
    def reader(hint):
        if live and hint["panel_id"] == live["panel_id"] and hint["account_code"] == live["account_code"]:
            return live
        return {"available": False}
    return await runtime_workers.run_in_thread(lambda: support_ui.begin_ticket(
        ctx, aid, body=body, attachment_file_id=file_id,
        ticket_type=str(payload.get("ticket_type", "general")), submit=True,
        panel_reader=reader if aid else None, parent_callback=f"v52:account:{aid}" if aid else "v52:tickets"))


MAX_SUPPORT_IMAGE_BYTES = 10 * 1024 * 1024
_SUPPORT_IMAGE_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def photo_attachment_decision(ctx, state, message):
    """SVC-62: who may attach an image, and which file_id to persist.

    Admission follows the FSM state and the workflow role, not a hard-coded
    end_user/rep gate: root/admin, rep and end user may all attach in a
    support state. Both Telegram photos and image documents are accepted
    with type/size validation. Returns (file_id, caption) or raises
    PermissionError/ValueError with a Persian, secret-free reason. The
    entrypoint (rep_bot.handle_photo) must call this before its role gate.
    """
    if state not in {"support_ticket_body", "support_reply"}:
        raise PermissionError("در این مرحله ارسال عکس پشتیبانی فعال نیست.")
    role = str(support._value(ctx, "persona", "") or support._value(ctx, "role", "")).lower()
    if role not in {"admin", "root", "super_admin", "rep", "representative", "user", "end_user"}:
        raise PermissionError("نقش شما اجازهٔ ارسال عکس پشتیبانی ندارد.")
    caption = str(getattr(message, "caption", "") or "")
    photos = getattr(message, "photo", None) or []
    if photos:
        largest = max(photos, key=lambda item: int(getattr(item, "file_size", 0) or 0))
        size = int(getattr(largest, "file_size", 0) or 0)
        if size > MAX_SUPPORT_IMAGE_BYTES:
            raise ValueError("حجم عکس بیش از سقف مجاز است.")
        return str(largest.file_id), caption
    document = getattr(message, "document", None)
    if document is not None:
        mime = str(getattr(document, "mime_type", "") or "").lower()
        if mime not in _SUPPORT_IMAGE_MIME:
            raise ValueError("فقط سند تصویری (JPEG/PNG/WebP/GIF) پذیرفته می‌شود.")
        if int(getattr(document, "file_size", 0) or 0) > MAX_SUPPORT_IMAGE_BYTES:
            raise ValueError("حجم سند تصویری بیش از سقف مجاز است.")
        return str(document.file_id), caption
    raise ValueError("عکس یا سند تصویری ارسال کنید.")
