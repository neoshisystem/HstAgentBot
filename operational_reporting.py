"""Stage nightly accounting and low-stock reports as encrypted durable deliveries."""
import json
import logging
import time

import database
from crypto_store import decrypt_secret, encrypt_secret
from goods_service import low_stock_events
from outbox_service import _atomic, enqueue_delivery
from report_router import _root_id, primary_bot_id
from report_service import nightly_metrics, reconcile_balances
from scheduler_service import claim_period_job, tehran_day_range, tehran_period

PURPOSE = "operational_report"
logger = logging.getLogger(__name__)


def _stage(kind, target, period, calculate, *, clock):
    now = int(clock())
    with database.get_db() as conn:
        claim = claim_period_job(conn, kind=kind, target=target, period=period, due_at=now, now=now)
        if claim is None:
            return False
        with _atomic(conn):
            current = int(clock())
            owns = conn.execute(
                "SELECT 1 FROM scheduled_jobs WHERE job_key=? AND state='running' "
                "AND lease_token=? AND lease_until>?",
                (claim["job_key"], claim["lease_token"], current),
            ).fetchone()
            if owns is None:
                return False
            result = calculate(conn)
            cipher = encrypt_secret(json.dumps(result, ensure_ascii=False), "hstagent/columns/v1")
            enqueue_delivery(
                conn, event_key="operational:" + claim["job_key"], bot_id=primary_bot_id(conn),
                chat_id=_root_id(conn), thread_id=None, purpose=PURPOSE,
                resource_type="scheduled_report", resource_id=claim["job_key"],
            )
            conn.execute(
                "UPDATE scheduled_jobs SET state='complete',result_json=?,lease_token=NULL,lease_until=NULL "
                "WHERE job_key=? AND state='running' AND lease_token=?",
                (json.dumps({"report_cipher": cipher}), claim["job_key"], claim["lease_token"]),
            )
        return True


def _nightly(conn, period, start, end):
    from report_service import read_snapshot
    with read_snapshot(conn):
        metrics = nightly_metrics(start, end, conn=conn)
        reconciliation = reconcile_balances(conn=conn)
    return {
        "kind": "nightly", "period": period, "metrics": metrics, "reconciliation": reconciliation,
        "text": (
            f"گزارش روز {period}\nفروش {metrics['gross_sales_toman']:,} تومان\n"
            f"عودت {metrics['refunds_toman']:,} تومان\nخالص {metrics['net_sales_toman']:,} تومان\n"
            f"موارد نیازمند بررسی مانده {len(reconciliation['alerts'])}"
        ),
    }


def _stock(conn, product_id, period):
    event = next((item for item in low_stock_events(conn=conn) if item["product_id"] == product_id), None)
    if event is None:
        # Inventory can recover after selection and before the claim.
        return {"kind": "stock_resolved", "period": period, "product_id": product_id, "text": ""}
    return {
        "kind": "low_stock", "period": period, "product_id": product_id,
        "available_count": event["available_count"], "threshold": event["threshold"],
        "text": f"موجودی کمِ {str(event['title'])[:120]}\nموجودی هنگام بررسی {event['available_count']}\nآستانه {event['threshold']}",
    }


def process_pending(*, clock=time.time):
    today, start, _end = tehran_period(int(clock()))
    period, prior_start, prior_end = tehran_period(start-1)
    try:
        _stage("reportnight", "root", period, lambda conn: _nightly(conn, period, prior_start, prior_end), clock=clock)
    except Exception as error:
        logger.warning("Nightly planning remains recoverable: %s", type(error).__name__)
    with database.get_db() as conn:
        outstanding = conn.execute(
            "SELECT job_key FROM scheduled_jobs WHERE kind='reportnight' AND state='running' "
            "AND lease_until<=? AND job_key LIKE 'reportnight:root:%' ORDER BY due_at LIMIT 50",
            (int(clock()),),
        ).fetchall()
    for row in outstanding:
        try:
            day = row["job_key"].removeprefix("reportnight:root:")
            day_start, day_end = tehran_day_range(day)
            if day_end <= start:
                _stage("reportnight", "root", day,
                       lambda conn: _nightly(conn, day, day_start, day_end), clock=clock)
        except Exception as error:
            logger.warning("Prior nightly report remains recoverable: %s", type(error).__name__)
    with database.get_db() as conn:
        events = low_stock_events(conn=conn)
    for event in events:
        product_id = event["product_id"]
        try:
            _stage("reportcron", f"low-stock-{product_id}", today,
                   lambda conn: _stock(conn, product_id, today), clock=clock)
        except Exception as error:
            logger.warning("Low-stock planning %s remains recoverable: %s", product_id, type(error).__name__)


def notice(conn, claim):
    if (claim["purpose"] != PURPOSE or claim["resource_type"] != "scheduled_report"
            or claim["thread_id"] is not None or claim["event_key"] != "operational:" + claim["resource_id"]
            or claim["bot_id"] != primary_bot_id(conn) or claim["chat_id"] != _root_id(conn)):
        return None
    row = conn.execute(
        "SELECT result_json FROM scheduled_jobs WHERE job_key=? AND state='complete' "
        "AND kind IN ('reportnight','reportcron')", (claim["resource_id"],),
    ).fetchone()
    if row is None:
        return None
    result = json.loads(decrypt_secret(json.loads(row[0])["report_cipher"], "hstagent/columns/v1"))
    if result["kind"] == "low_stock":
        active = any(item["product_id"] == result["product_id"] for item in low_stock_events(conn=conn))
        if not active:
            return None
    if not result.get("text"):
        return None
    return {"text": result["text"], "admin_report": True}
