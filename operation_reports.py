"""Root-only, paginated reconciliation across registered bots, without action payloads."""
import re

import config
import database
from report_service import read_snapshot
from panel_effects import node_application_unverified


def operation_page(ctx, operation_id=None, *, page=1, page_size=20):
    root = int(config.ADMIN_TELEGRAM_ID or 0)
    if root <= 0 or int(ctx.get("actor_tg_id") or 0) != root:
        raise PermissionError("صف تطبیق فقط برای مدیر اصلی است.")
    page, page_size = max(1,int(page)), max(1,min(int(page_size),50))
    if operation_id is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,36}", str(operation_id)):
        raise ValueError("شناسهٔ عملیات معتبر نیست.")
    with database.get_db() as conn, read_snapshot(conn):
        current = conn.execute("SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active'",
                               (int(ctx.get("bot_id") or 0),)).fetchone()
        if current is None:
            raise PermissionError("هویت بات جاری فعال و ثبت‌شده نیست.")
        # Historical disabled bots can still have unresolved obligations. Root
        # may inspect them, without granting an execution route or changing bots.
        predicate = "p.operation_id=?" if operation_id else "p.state IN ('prepared','dispatching','needs_reconciliation')"
        params = (str(operation_id),) if operation_id else ()
        source = "FROM panel_operations p JOIN bot_registry b ON b.bot_id=p.bot_id WHERE " + predicate
        total = int(conn.execute("SELECT COUNT(*) " + source,params).fetchone()[0])
        pages = max(1,(total+page_size-1)//page_size)
        page = min(page,pages)
        rows = conn.execute(
            "SELECT p.operation_id,p.order_id,p.actor_tg_id,p.bot_id,p.account_id,p.panel_id,p.kind,p.state,"
            "p.created_at,p.updated_at,p.evidence_json " + source + " ORDER BY p.updated_at DESC,p.operation_id DESC LIMIT ? OFFSET ?",
            (*params,page_size,(page-1)*page_size),
        ).fetchall()
        operations = []
        for row in rows:
            record = dict(row)
            record["node_apply_unverified"] = node_application_unverified(record.pop("evidence_json"))
            operations.append(record)
        return {"operations":operations,"total":total,"page":page,"total_pages":pages}
