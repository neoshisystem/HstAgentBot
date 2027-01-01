"""Single-claim, Tehran-period scheduler for non-mutating report jobs."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
import json
import secrets
import sqlite3
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")
WATCHDOG_INTERVAL_SECONDS = 300
MAX_JOB_ATTEMPTS = 3
JOB_RETRY_BACKOFF_SECONDS = 900
_NON_MUTATING_KINDS = frozenset({
    "report", "reportcron", "reportnight", "reporttest", "pendingreceipts",
    "paymentreport", "supportreport", "errorreport", "backupfile",
})


class SchedulerError(ValueError):
    """Invalid or unsafe scheduled job request."""


def _positive(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise SchedulerError(f"{label} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise SchedulerError(f"{label} must be a positive integer") from None
    if result <= 0:
        raise SchedulerError(f"{label} must be a positive integer")
    return result


def _epoch(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SchedulerError(f"{label} must be a non-negative UTC epoch integer")
    return value


def tehran_day_range(day: date | str) -> tuple[int, int]:
    """Return [start,end) UTC epoch seconds for one Asia/Tehran calendar day."""
    if isinstance(day, str):
        try:
            selected = date.fromisoformat(day)
        except ValueError:
            raise SchedulerError("day must be an ISO calendar date") from None
    elif isinstance(day, date):
        selected = day
    else:
        raise SchedulerError("day must be a date or ISO calendar date")
    local_start = datetime.combine(selected, time.min, tzinfo=TEHRAN)
    local_end = datetime.combine(date.fromordinal(selected.toordinal() + 1),
                                 time.min, tzinfo=TEHRAN)
    return (
        int(local_start.astimezone(timezone.utc).timestamp()),
        int(local_end.astimezone(timezone.utc).timestamp()),
    )


def tehran_period(now: int) -> tuple[str, int, int]:
    """Return Tehran YYYY-MM-DD and its corresponding UTC half-open range."""
    timestamp = _epoch(now, "now")
    local_day = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(TEHRAN).date()
    start_utc, end_utc = tehran_day_range(local_day)
    return local_day.isoformat(), start_utc, end_utc


def claim_period_job(
    conn: sqlite3.Connection,
    *,
    kind: str,
    target: str | int,
    period: str,
    due_at: int,
    now: int,
    lease_seconds: int = WATCHDOG_INTERVAL_SECONDS,
) -> dict[str, Any] | None:
    """Claim a period once, recovering expired report/planning claims with a new token."""
    selected_kind = str(kind or "").strip().lower()
    selected_target = str(target).strip()
    selected_period = str(period).strip()
    if not selected_kind or not selected_target or not selected_period:
        raise SchedulerError("kind, target and period are required")
    if len(selected_kind) > 80 or len(selected_target) > 160 or len(selected_period) > 80:
        raise SchedulerError("job key component is too long")
    due = _epoch(due_at, "due_at")
    current = _epoch(now, "now")
    lease = _positive(lease_seconds, "lease_seconds")
    if lease > 3600:
        raise SchedulerError("lease_seconds cannot exceed one hour")
    if due > current:
        return None
    key = f"{selected_kind}:{selected_target}:{selected_period}"
    token = secrets.token_urlsafe(18)
    if conn.in_transaction:
        raise SchedulerError("claim_period_job requires an idle connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(
            "INSERT INTO scheduled_jobs(job_key,kind,due_at,state,lease_token,lease_until) "
            "VALUES(?,?,?,'running',?,?) ON CONFLICT(job_key) DO NOTHING",
            (key, selected_kind, due, token, current + lease),
        )
        if cursor.rowcount != 1:
            recoverable = selected_kind in _NON_MUTATING_KINDS or selected_kind in {
                "expiry_warning", "reservation_watchdog",
            }
            changed = conn.execute(
                "UPDATE scheduled_jobs SET state='running',lease_token=?,lease_until=? "
                "WHERE job_key=? AND kind=? AND state='running' AND lease_until<=?",
                (token, current + lease, key, selected_kind, current),
            ) if recoverable else None
            if recoverable and (changed is None or changed.rowcount != 1):
                # SVC-57: a failed non-mutating period job is retried with
                # bounded backoff recorded in result_json, then dead-letters
                # as 'failed' for the operator instead of vanishing.
                row = conn.execute(
                    "SELECT state,result_json FROM scheduled_jobs WHERE job_key=? AND kind=?",
                    (key, selected_kind)).fetchone()
                if row is not None and row[0] == "failed":
                    try:
                        prior = json.loads(row[1] or "{}")
                    except (TypeError, ValueError):
                        prior = {}
                    attempts = int(prior.get("attempts") or 1)
                    next_retry = int(prior.get("next_retry_at") or 0)
                    if attempts < MAX_JOB_ATTEMPTS and next_retry <= current:
                        changed = conn.execute(
                            "UPDATE scheduled_jobs SET state='running',lease_token=?,"
                            "lease_until=? WHERE job_key=? AND kind=? AND state='failed'",
                            (token, current + lease, key, selected_kind))
            if changed is None or changed.rowcount != 1:
                conn.rollback()
                return None
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return {"job_key": key, "kind": selected_kind, "target": selected_target,
            "period": selected_period, "due_at": due, "lease_token": token,
            "lease_until": current + lease}


EXPIRY_WARNING_DAYS = 3
EXPIRY_WARNING_KIND = "expiry_warning"

#: The two columns a warning needs. ``accounts.enable`` is the panel-side flag and
#: ``expiry_time`` is the panel-side expiry, both mirrored locally on every sync.
_EXPIRY_WARNING_SQL = (
    "SELECT a.id, a.account_code, a.email, a.expiry_time, a.owner_tg_id, a.rep_id, "
    "COALESCE(r.telegram_id, 0) AS rep_tg_id "
    "FROM accounts a LEFT JOIN representatives r ON r.id = a.rep_id "
    # SVC-60: quota-exhausted/on-hold accounts (enable=0) still need the
    # renewal warning; only deleted accounts are excluded.
    "WHERE a.deleted_at IS NULL "
    "AND a.expiry_time IS NOT NULL "
    "AND (CASE WHEN a.expiry_time>100000000000 THEN a.expiry_time/1000 ELSE a.expiry_time END) > ? "
    "AND (CASE WHEN a.expiry_time>100000000000 THEN a.expiry_time/1000 ELSE a.expiry_time END) <= ? "
    "AND NOT EXISTS(SELECT 1 FROM scheduled_jobs j WHERE j.job_key='expiry_warning:'||a.id||':'||? "
    "AND (j.state<>'running' OR j.lease_until>?)) "
    "ORDER BY a.expiry_time, a.id LIMIT ?"
)


def due_expiry_warnings(
    conn: sqlite3.Connection,
    *,
    now: int,
    within_seconds: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Claim the next unplanned page for the Tehran day, including expired claims.

    The caller atomically enqueues each warning and completes its planning job.
    Completed and actively claimed rows leave room for subsequent pages.
    """
    timestamp = _epoch(now, "now")
    window = EXPIRY_WARNING_DAYS * 86400 if within_seconds is None else _positive(
        within_seconds, "within_seconds")
    horizon = timestamp + window
    size = _positive(limit, "limit")
    if size > 500:
        raise SchedulerError("limit cannot exceed 500")
    period, _start, _end = tehran_period(timestamp)
    rows = conn.execute(_EXPIRY_WARNING_SQL, (timestamp, horizon, period, timestamp, size)).fetchall()
    claimed: list[dict[str, Any]] = []
    for row in rows:
        account_id = int(row["id"])
        claim = claim_period_job(
            conn, kind=EXPIRY_WARNING_KIND, target=str(account_id),
            period=period, due_at=timestamp, now=timestamp,
        )
        if claim is None:
            continue
        expiry = int(row["expiry_time"])
        expiry_seconds = expiry // 1000 if expiry > 100000000000 else expiry
        claimed.append({
            "account_id": account_id,
            "account_code": str(row["account_code"] or ""),
            "email": str(row["email"] or ""),
            "expiry_time": expiry,
            "owner_tg_id": None if row["owner_tg_id"] is None else int(row["owner_tg_id"]),
            "rep_id": None if row["rep_id"] is None else int(row["rep_id"]),
            "rep_tg_id": int(row["rep_tg_id"] or 0),
            "days_left": max(0, (expiry_seconds - timestamp) // 86400),
            "job_key": claim["job_key"],
            "lease_token": claim["lease_token"],
            "tehran_date": period,
        })
    return claimed


def run_due_jobs(
    conn: sqlite3.Connection,
    jobs: Iterable[Mapping[str, Any]],
    *,
    handlers: Mapping[str, Callable[[Mapping[str, Any]], Any]],
    now: int,
) -> list[dict[str, Any]]:
    """Run due report handlers after durable claims; operational mutations stay elsewhere."""
    current = _epoch(now, "now")
    outcomes: list[dict[str, Any]] = []
    for spec in jobs:
        kind = str(spec.get("kind", "")).strip().lower()
        if kind not in _NON_MUTATING_KINDS:
            outcomes.append({"kind": kind, "state": "delegated_to_operation_worker"})
            continue
        handler = handlers.get(kind)
        if not callable(handler):
            outcomes.append({"kind": kind, "state": "no_handler"})
            continue
        claim = claim_period_job(
            conn, kind=kind, target=spec.get("target", ""),
            period=spec.get("period", ""), due_at=spec.get("due_at"),
            now=current,
        )
        if claim is None:
            outcomes.append({"kind": kind, "state": "already_claimed_or_not_due"})
            continue
        # No DB transaction is held while a job handler runs.
        try:
            result = handler(dict(spec))
        except Exception as exc:
            prior_row = conn.execute(
                "SELECT result_json FROM scheduled_jobs WHERE job_key=?",
                (claim["job_key"],)).fetchone()
            try:
                prior = json.loads((prior_row[0] if prior_row else None) or "{}")
            except (TypeError, ValueError):
                prior = {}
            attempts = int(prior.get("attempts") or 0) + 1
            dead = attempts >= MAX_JOB_ATTEMPTS
            conn.execute(
                "UPDATE scheduled_jobs SET state='failed',result_json=? "
                "WHERE job_key=? AND state='running' AND lease_token=?",
                (json.dumps({"error_type": type(exc).__name__, "attempts": attempts,
                             "next_retry_at": current + JOB_RETRY_BACKOFF_SECONDS * attempts,
                             "dead_letter": dead}, sort_keys=True),
                 claim["job_key"], claim["lease_token"]),
            )
            conn.commit()
            outcomes.append({"job_key": claim["job_key"], "state": "failed",
                             "error_type": type(exc).__name__, "attempts": attempts,
                             "dead_letter": dead})
            continue
        changed = conn.execute(
            "UPDATE scheduled_jobs SET state='complete',result_json=? "
            "WHERE job_key=? AND state='running' AND lease_token=?",
            (json.dumps({"status": "complete"}, sort_keys=True),
             claim["job_key"], claim["lease_token"]),
        )
        conn.commit()
        outcomes.append({"job_key": claim["job_key"], "state": "complete" if changed.rowcount else "lease_lost",
                         "result": result})
    return outcomes


__all__ = [
    "EXPIRY_WARNING_DAYS", "EXPIRY_WARNING_KIND", "SchedulerError",
    "WATCHDOG_INTERVAL_SECONDS", "claim_period_job", "due_expiry_warnings",
    "run_due_jobs", "tehran_day_range", "tehran_period", "backup_period_spec",
    "retention_plan", "apply_retention", "MAX_JOB_ATTEMPTS",
]


def backup_period_spec(now: int) -> dict[str, Any]:
    """Daily scheduled-backup job spec (SVC-57); installer timer is primary."""
    period, start, _end = tehran_period(now)
    return {"kind": "backupfile", "target": "daily", "period": period,
            "due_at": start}


def retention_plan(conn, *, now: int, sent_outbox_days: int = 180,
                   complete_job_days: int = 180) -> dict[str, Any]:
    """SVC-66 dry-run retention counts. Never touches user/financial records.

    Only already-sent outbox rows and completed scheduled jobs past the
    horizon are candidates; support/receipt/audit/financial data is reported
    as preserved, not deleted, until an owner-approved policy exists.
    """
    timestamp = _epoch(now, "now")
    def count(sql, params):
        try:
            return int(conn.execute(sql, params).fetchone()[0])
        except sqlite3.Error:
            return 0
    return {
        "dry_run": True,
        "sent_outbox_candidates": count(
            "SELECT COUNT(*) FROM delivery_outbox WHERE state='sent' "
            "AND COALESCE(next_attempt_at,0) < ?", (timestamp - sent_outbox_days * 86400,)),
        "complete_job_candidates": count(
            "SELECT COUNT(*) FROM scheduled_jobs WHERE state='complete' AND due_at < ?",
            (timestamp - complete_job_days * 86400,)),
        "preserved": ["bot_users", "financial_ledger", "payment_orders",
                      "support_tickets", "payment_receipts", "audit_logs"],
    }


def apply_retention(conn, *, now: int, confirm: bool = False, **kwargs) -> dict[str, Any]:
    """Apply retention_plan only with explicit confirmation; default dry-run."""
    plan = retention_plan(conn, now=now, **kwargs)
    if not confirm:
        return {**plan, "applied": False}
    timestamp = _epoch(now, "now")
    sent_days = int(kwargs.get("sent_outbox_days", 180))
    job_days = int(kwargs.get("complete_job_days", 180))
    deleted_outbox = deleted_jobs = 0
    try:
        deleted_outbox = conn.execute(
            "DELETE FROM delivery_outbox WHERE state='sent' AND COALESCE(next_attempt_at,0) < ?",
            (timestamp - sent_days * 86400,)).rowcount
    except sqlite3.Error:
        pass
    try:
        deleted_jobs = conn.execute(
            "DELETE FROM scheduled_jobs WHERE state='complete' AND due_at < ?",
            (timestamp - job_days * 86400,)).rowcount
    except sqlite3.Error:
        pass
    conn.commit()
    return {**plan, "dry_run": False, "applied": True,
            "deleted_sent_outbox": max(0, deleted_outbox),
            "deleted_complete_jobs": max(0, deleted_jobs)}
