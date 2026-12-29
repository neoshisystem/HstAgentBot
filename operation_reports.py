"""Root-only, paginated reconciliation across registered bots, without action payloads."""
import json
import re
import time

import config
import database
from report_service import read_snapshot
from panel_effects import node_application_unverified
from purchase_references import find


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
            "SELECT p.operation_id,p.order_id,p.actor_tg_id,p.bot_id,p.account_id,p.panel_id,p.kind,p.state,p.generation,"
            "p.created_at,p.updated_at,p.evidence_json " + source + " ORDER BY p.updated_at DESC,p.operation_id DESC LIMIT ? OFFSET ?",
            (*params,page_size,(page-1)*page_size),
        ).fetchall()
        operations = []
        for row in rows:
            record = dict(row)
            if record["order_id"] and record["bot_id"] == ctx["bot_id"]:
                record["order_reference"] = find(conn, "S", record["order_id"])
            record["readback_job"] = bool(operation_id and record["bot_id"] == ctx["bot_id"]
                and record["order_id"] and record["kind"] in {"vpn_buy", "vpn_renew", "vpn_addon"}
                and conn.execute("SELECT 1 FROM scheduled_jobs j JOIN payment_orders o ON o.order_id=? "
                                 "WHERE j.job_key=? AND j.kind='fulfill_order' AND j.state='operator_review' "
                                 "AND o.status='accepted' AND o.bot_id=? AND o.purpose=?",
                                 (record["order_id"], f"fulfill:order:{record['order_id']}",
                                  record["bot_id"], record["kind"])).fetchone())
            evidence = record.pop("evidence_json")
            record["node_apply_unverified"] = node_application_unverified(evidence)
            recovery = {}
            try:
                parsed = json.loads(evidence or "{}")
                if isinstance(parsed, dict):
                    recovery = parsed.get("unknown_recovery") or {}
                    record["classification"] = parsed.get("classification")
            except (ValueError, TypeError):
                pass
            if isinstance(recovery, dict):
                for key in ("probes", "next_probe_at", "escalated_at",
                            "dead_letter_at", "escalation_reason", "reason"):
                    record[key] = recovery.get(key)
                first = recovery.get("first_unknown_at") or record["created_at"]
                record["unknown_age_seconds"] = max(
                    0, int(time.time()) - int(first))
            if operation_id and record["kind"] == "vpn_buy":
                from radar_incidents import purchase_readback_detail

                incident = purchase_readback_detail(
                    conn, ctx["bot_id"], operation_id=record["operation_id"],
                )
                if incident is not None:
                    record["radar_tracking_id"] = incident[0]
            operations.append(record)
        return {"operations":operations,"total":total,"page":page,"total_pages":pages}


def unknown_backlog(ctx, *, now=None):
    """Root-only UNKNOWN backlog alarm data (INV-07): counts + oldest age."""
    root = int(config.ADMIN_TELEGRAM_ID or 0)
    if root <= 0 or int(ctx.get("actor_tg_id") or 0) != root:
        raise PermissionError("صف تطبیق فقط برای مدیر اصلی است.")
    now = int(time.time()) if now is None else int(now)
    with database.get_db() as conn, read_snapshot(conn):
        current = conn.execute(
            "SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active'",
            (int(ctx.get("bot_id") or 0),)).fetchone()
        if current is None:
            raise PermissionError("هویت بات جاری فعال و ثبت‌شده نیست.")
        row = conn.execute(
            "SELECT COUNT(*) AS total,"
            "SUM(CASE WHEN json_extract(evidence_json,"
            "'$.unknown_recovery.escalated_at') IS NOT NULL THEN 1 ELSE 0 END)"
            " AS escalated,"
            "SUM(CASE WHEN json_extract(evidence_json,"
            "'$.unknown_recovery.dead_letter_at') IS NOT NULL THEN 1 ELSE 0 END)"
            " AS dead_letter,"
            "MIN(COALESCE(json_extract(evidence_json,"
            "'$.unknown_recovery.first_unknown_at'),created_at)) AS oldest "
            "FROM panel_operations WHERE state='needs_reconciliation'"
        ).fetchone()
        oldest = row["oldest"]
        return {"total_unknown": int(row["total"] or 0),
                "escalated": int(row["escalated"] or 0),
                "dead_letter": int(row["dead_letter"] or 0),
                "oldest_age_seconds": max(0, now - int(oldest)) if oldest else 0}
