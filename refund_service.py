"""Manual bank-refund requests backed by ledger-derived wallet holds."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
import sqlite3
import uuid
import secrets
import hashlib
from collections.abc import Iterator, Mapping

from crypto_store import decrypt_secret, encrypt_secret
from financial_service import (
    _sync_projection_cache, _wallet_balance, wallet_available_for_refund, post_entry,
)


class RefundError(ValueError):
    """A manual refund cannot be safely requested or finalized."""


class RefundConflict(RefundError):
    """A refund key or terminal decision conflicts with an earlier action."""


class RefundUnauthorized(RefundError):
    """Only the configured root administrator may finalize a bank refund."""


class RefundFundsUnavailable(RefundError):
    """The wallet cannot fund the requested refund without spending held funds."""


@contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a sqlite3.Connection")
    if conn.in_transaction:
        conn.execute("SAVEPOINT w08_refund")
        try:
            yield
            conn.execute("RELEASE SAVEPOINT w08_refund")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT w08_refund")
            conn.execute("RELEASE SAVEPOINT w08_refund")
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def _positive(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RefundError(f"{name} must be a positive integer")
    return value


def _root_admin_id() -> int:
    import config
    value = getattr(config, "ADMIN_TELEGRAM_ID", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RefundUnauthorized("configured root administrator identity is unavailable")
    return value


def _merchant(merchant_key: str) -> tuple[str, int | None]:
    if merchant_key == "root":
        return "wallet:root", None
    match = re.fullmatch(r"rep:([1-9][0-9]*)", merchant_key or "")
    if match is None:
        raise RefundError("merchant_key is invalid")
    rep_id = int(match.group(1))
    return f"wallet:rep:{rep_id}", rep_id


def _audit(conn: sqlite3.Connection, *, actor_id: int, refund_id: str,
           decision: str, amount: int, now: int, cipher: str) -> None:
    details = json.dumps(
        {"refund_id": refund_id, "decision": decision, "amount_toman": amount},
        sort_keys=True, separators=(",", ":"),
    )
    conn.execute(
        "INSERT INTO audit_logs(rep_id,account_code,email,action,actor_id,actor_name,"
        "details_json,result_status,details_cipher) VALUES(NULL,'','',?,?, ?,?,'recorded',?)",
        (f"bank_refund.{decision}", actor_id, "root-admin", details, cipher),
    )


def review_target(conn, kind, resource_key):
    conn.execute("INSERT OR IGNORE INTO financial_review_targets(token,kind,resource_key) VALUES(?,?,?)",
                 (secrets.token_urlsafe(12),kind,resource_key))
    return dict(conn.execute("SELECT * FROM financial_review_targets WHERE kind=? AND resource_key=?",(kind,resource_key)).fetchone())


def decision_data(decision, review_note, bank_reference=None, destination=None, amount_toman=None):
    return {"decision":decision,"review_note":str(review_note or "").strip(),
            "bank_reference":str(bank_reference or "").strip() or None,
            "destination":str(destination or "").strip() or None,"amount_toman":amount_toman}


def decision_payload(data):
    return {"decision_digest":hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(",", ":")).encode()).hexdigest()}


def _reserve_bank_reference(conn,reference,refund_id):
    def digest(value):
        return hashlib.sha256("".join(value.casefold().split()).encode()).hexdigest()
    # Historical settled cases may predate the reference index. Index their sealed
    # evidence inside the same writer transaction before accepting another proof.
    try:
        last_key=None
        while True:
            historical=conn.execute("SELECT r.refund_id,r.evidence_cipher FROM refund_requests r LEFT JOIN refund_bank_references b "
                "ON b.refund_id=r.refund_id WHERE r.state='settled' AND b.refund_id IS NULL AND (? IS NULL OR r.refund_id>?) "
                "ORDER BY r.refund_id LIMIT 100",(last_key,last_key)).fetchall()
            if not historical:
                break
            for old in historical:
                proof=json.loads(decrypt_secret(old[1],"hstagent/columns/v1"))
                old_reference=str(proof.get("bank_reference") or "").strip()
                if not old_reference:
                    raise RefundConflict("historical settled refund needs bank evidence reconciliation")
                conn.execute("INSERT INTO refund_bank_references(reference_hash,refund_id) VALUES(?,?)",(digest(old_reference),old[0]))
            last_key=historical[-1][0]
        conn.execute("INSERT INTO refund_bank_references(reference_hash,refund_id) VALUES(?,?)",(digest(reference),refund_id))
    except sqlite3.IntegrityError as exc:
        raise RefundConflict("bank reference already belongs to another refund") from exc


def refundable_order_amount(conn, order_id, *, exclude_refund=None):
    from telegram_identity import family, placeholders

    order=conn.execute("SELECT actor_tg_id,merchant_key FROM payment_orders WHERE order_id=?",(order_id,)).fetchone()
    if order is None:
        return 0
    user,merchant=order
    users = family(conn, user)
    marks = placeholders(users)
    paid=conn.execute("SELECT COALESCE(SUM(amount_toman),0) FROM payment_receipts WHERE order_id=? AND status='approved'",(order_id,)).fetchone()[0]
    paid+=conn.execute("SELECT COALESCE(SUM(amount_toman),0) FROM payment_attempts WHERE order_id=? AND state='succeeded' AND external_payment_key IS NOT NULL",(order_id,)).fetchone()[0]
    paid+=conn.execute(f"SELECT COALESCE(SUM(amount),0) FROM financial_ledger WHERE order_id=? AND user_id IN ({marks}) AND merchant_key=? "
                       "AND ledger_scope='wallet' AND transaction_type='debit' AND business_key LIKE ?",
                       (order_id,*users,merchant,f"order:{order_id}:capture:%")).fetchone()[0]
    credited=conn.execute(f"SELECT COALESCE(SUM(amount),0) FROM financial_ledger WHERE order_id=? AND user_id IN ({marks}) AND merchant_key=? "
                          "AND ledger_scope='wallet' AND transaction_type='credit'",(order_id,*users,merchant)).fetchone()[0]
    reserved=conn.execute("SELECT COALESCE(SUM(amount_toman),0) FROM refund_requests WHERE order_id=? "
                          "AND state IN ('processing','unknown','settled') AND (? IS NULL OR refund_id<>?)",
                          (order_id,exclude_refund,exclude_refund)).fetchone()[0]
    return max(min(paid,credited)-reserved,0)


def request_bank_refund(
    conn: sqlite3.Connection,
    *,
    refund_id: str,
    merchant_key: str,
    user_tg_id: int,
    requester_tg_id: int,
    amount_toman: int,
    bank_details: Mapping[str, object],
    now: int,
    order_id: str | None = None,
    reopen_rejected: bool = False,
    expected_revision: int | None = None,
) -> dict:
    """Create a processing request and an active hold without changing posted balance."""
    from telegram_identity import current, retired

    user_tg_id = _positive(user_tg_id, "user_tg_id")
    requester_tg_id = _positive(requester_tg_id, "requester_tg_id")
    amount_toman = _positive(amount_toman, "amount_toman")
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise RefundError("now must be a non-negative UTC epoch integer")
    if not isinstance(refund_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", refund_id):
        raise RefundError("refund_id must be a stable non-empty idempotency key")
    if not isinstance(bank_details, Mapping):
        raise RefundError("bank_details must be a mapping")
    destination = str(bank_details.get("destination") or "").strip()
    if not destination:
        raise RefundError("bank destination is required")
    wallet_prefix, _ = _merchant(merchant_key)
    details_json = json.dumps(dict(bank_details), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    details_cipher = encrypt_secret(details_json, "hstagent/columns/v1")
    hold_key = f"refund:{refund_id}:wallet"
    with _atomic(conn):
        user_tg_id = current(conn, user_tg_id)
        if retired(conn, requester_tg_id) or requester_tg_id not in {user_tg_id, _root_admin_id()}:
            raise RefundUnauthorized("only the current wallet owner or configured root may request this refund")
        source_key = f"{wallet_prefix}:{user_tg_id}"
        target=review_target(conn,"refund",refund_id)
        if expected_revision is not None and target["revision"]!=expected_revision:
            raise RefundConflict("refund form revision is stale")
        prior = conn.execute(
            "SELECT order_id,merchant_key,user_tg_id,amount_toman,state,bank_details_cipher,wallet_hold_key "
            "FROM refund_requests WHERE refund_id=?",
            (refund_id,),
        ).fetchone()
        reopening=prior is not None and prior[4]=="rejected" and reopen_rejected
        if prior is not None and not reopening:
            try:
                same_details = decrypt_secret(str(prior[5]), "hstagent/columns/v1") == details_json
            except Exception as exc:
                raise RefundConflict("stored refund bank details failed authentication") from exc
            if (prior[0] == order_id and str(prior[1]) == merchant_key and int(prior[2]) == user_tg_id
                    and int(prior[3]) == amount_toman and str(prior[6]) == hold_key and same_details):
                return {"refund_id": refund_id, "state": str(prior[4]), "amount_toman":int(prior[3]),
                        "hold_state":"active" if prior[4] in {"processing","unknown"} else ("captured" if prior[4]=="settled" else "released"),"replayed": True}
            raise RefundConflict("refund_id is already bound to different request data")
        if reopening and (prior[0]!=order_id or prior[1]!=merchant_key or prior[2]!=user_tg_id):
            raise RefundConflict("reopened refund cannot change order or wallet ownership")
        if order_id is not None:
            order = conn.execute(
                "SELECT actor_tg_id,merchant_key,status FROM payment_orders WHERE order_id=?",
                (order_id,),
            ).fetchone()
            if order is None or current(conn, order[0]) != user_tg_id or str(order[1]) != merchant_key:
                raise RefundError("refund order does not belong to this payer and merchant")
            if str(order[2]) not in {"accepted", "completed", "exception", "closed_refunded"}:
                raise RefundError("only a previously paid or failed-paid order can be refunded")
            if amount_toman>refundable_order_amount(conn,order_id,exclude_refund=refund_id):
                raise RefundFundsUnavailable("refund exceeds verified and credited funds of this order")
        available = wallet_available_for_refund(conn,merchant_key,user_tg_id)
        if available is None or amount_toman > available:
            raise RefundFundsUnavailable(
                f"refund amount {amount_toman} exceeds spendable wallet balance {available}"
            )
        if reopening:
            old_details=json.loads(decrypt_secret(prior[5],"hstagent/columns/v1"))
            conn.execute("UPDATE refund_requests SET state='processing',amount_toman=?,bank_details_cipher=?,evidence_cipher=NULL,reviewer_tg_id=NULL,settled_at=NULL "
                         "WHERE refund_id=? AND state='rejected'",(amount_toman,details_cipher,refund_id))
            changed=conn.execute("UPDATE wallet_refund_holds SET state='active',amount_toman=?,created_at=? WHERE hold_key=? AND state='released'",(amount_toman,now,hold_key))
            if changed.rowcount!=1:
                raise RefundConflict("rejected request has no released hold to reopen")
            conn.execute("UPDATE financial_review_targets SET revision=revision+1 WHERE token=?",(target["token"],))
            cipher=encrypt_secret(json.dumps({"before":old_details,"after":dict(bank_details)},ensure_ascii=False),"hstagent/columns/v1")
            _audit(conn,actor_id=requester_tg_id,refund_id=refund_id,decision="reopened",amount=amount_toman,now=now,cipher=cipher)
            return {"refund_id":refund_id,"state":"processing","amount_toman":amount_toman,"hold_state":"active","replayed":False}
        conn.execute(
            "INSERT INTO refund_requests(refund_id,order_id,merchant_key,user_tg_id,amount_toman,"
            "state,wallet_hold_key,bank_details_cipher,evidence_cipher,reviewer_tg_id,created_at,settled_at) "
            "VALUES(?,?,?,?,?,'processing',?,?,NULL,NULL,?,NULL)",
            (refund_id, order_id, merchant_key, user_tg_id, amount_toman, hold_key, details_cipher, now),
        )
        conn.execute(
            "INSERT INTO wallet_refund_holds(hold_key,merchant_key,user_tg_id,amount_toman,state,created_at) "
            "VALUES(?,?,?,?,'active',?)",
            (hold_key, merchant_key, user_tg_id, amount_toman, now),
        )
        return {
            "refund_id": refund_id, "state": "processing", "amount_toman": amount_toman,
            "available_after_hold": available - amount_toman, "replayed": False,
        }


def _consume_refund_nonce(
    conn: sqlite3.Connection, *, nonce: str, bot_id: int, reviewer_tg_id: int,
    refund_id: str, now: int, revision: int, payload: dict,
    action: str = "refund.finalize", target_type: str = "refund_request",
) -> None:
    if not isinstance(nonce, str) or not re.fullmatch(r"[A-Za-z0-9_-]{24}", nonce):
        raise RefundUnauthorized("a valid 24-character one-use confirmation nonce is required")
    row = conn.execute(
        "SELECT action,target_type,target_id,expected_revision,expires_at,consumed_at,bot_id,actor_tg_id,payload_json "
        "FROM action_confirmations WHERE nonce=?",
        (nonce,),
    ).fetchone()
    if (
        row is None or str(row[0]) != action or str(row[1]) != target_type
        or str(row[2]) != refund_id or int(row[3]) != revision or int(row[4]) <= now
        or row[5] is not None or int(row[6]) != bot_id or int(row[7]) != reviewer_tg_id
        or json.loads(row[8])!=payload
    ):
        raise RefundUnauthorized("refund confirmation is invalid, expired, consumed or out of scope")
    changed = conn.execute(
        "UPDATE action_confirmations SET consumed_at=? WHERE nonce=? AND action=? "
        "AND target_type=? AND target_id=? AND expected_revision=? "
        "AND actor_tg_id=? AND bot_id=? AND consumed_at IS NULL AND expires_at>?",
        (now, nonce, action, target_type, refund_id, revision, reviewer_tg_id, bot_id, now),
    )
    if changed.rowcount != 1:
        raise RefundConflict("refund confirmation was consumed concurrently")


def finalize_bank_refund(
    conn: sqlite3.Connection,
    *,
    refund_id: str,
    reviewer_tg_id: int,
    bot_id: int,
    nonce: str,
    decision: str,
    review_note: str,
    now: int,
    bank_reference: str | None = None,
    destination: str | None = None,
    amount_toman: int | None = None,
) -> dict:
    """Root-only second step: settle once, release on rejection, or retain hold on UNKNOWN."""
    reviewer_tg_id = _positive(reviewer_tg_id, "reviewer_tg_id")
    bot_id = _positive(bot_id, "bot_id")
    if reviewer_tg_id != _root_admin_id():
        raise RefundUnauthorized("bank refunds require the configured root administrator")
    if decision not in {"settled", "rejected", "unknown"}:
        raise RefundError("decision must be settled, rejected or unknown")
    note = str(review_note or "").strip()
    if len(note) < 8:
        raise RefundError("a root review note of at least eight characters is required")
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise RefundError("now must be a non-negative UTC epoch integer")

    with _atomic(conn):
        row = conn.execute(
            "SELECT order_id,merchant_key,user_tg_id,amount_toman,state,wallet_hold_key,"
            "bank_details_cipher,evidence_cipher FROM refund_requests WHERE refund_id=?",
            (refund_id,),
        ).fetchone()
        if row is None:
            raise RefundError("refund request does not exist")
        state, amount, hold_key = str(row[4]), int(row[3]), str(row[5])
        if state in {"settled","rejected"} or (state=="unknown" and decision=="unknown"):
            if state == decision:
                ledger = conn.execute(
                    "SELECT id FROM financial_ledger WHERE business_key=?",
                    (f"refund:{refund_id}:wallet-debit",),
                ).fetchone() if decision == "settled" else None
                return {"refund_id": refund_id, "state": state, "amount_toman":amount,"replayed": True,
                        "ledger_id": int(ledger[0]) if ledger else None}
            raise RefundConflict("refund request is already terminal; UNKNOWN is never auto-retried")
        if state not in {"processing","unknown"}:
            raise RefundConflict("refund is not awaiting a bank decision")
        if state=="unknown" and not str(bank_reference or "").strip():
            raise RefundConflict("UNKNOWN resolution needs bank evidence and a new confirmation")
        target_meta=review_target(conn,"refund",refund_id)
        _consume_refund_nonce(
            conn, nonce=nonce, bot_id=bot_id, reviewer_tg_id=reviewer_tg_id,
            refund_id=refund_id, now=now,revision=target_meta["revision"],
            payload=decision_payload(decision_data(decision,note,bank_reference,destination,amount_toman)),
        )
        hold = conn.execute(
            "SELECT state,amount_toman,merchant_key,user_tg_id FROM wallet_refund_holds WHERE hold_key=?",
            (hold_key,),
        ).fetchone()
        if hold is None or tuple(hold)!=("active",amount,str(row[1]),int(row[2])):
            raise RefundConflict("active refund hold is missing or inconsistent")

        evidence = {"refund_id": refund_id, "decision": decision, "review_note": note}
        if decision == "settled":
            reference = str(bank_reference or "").strip()
            target = str(destination or "").strip()
            if not reference or not target or isinstance(amount_toman, bool) or amount_toman != amount:
                raise RefundError("settlement requires bank reference, destination and exact amount")
            try:
                requested_details = json.loads(decrypt_secret(str(row[6]), "hstagent/columns/v1"))
            except Exception as exc:
                raise RefundConflict("encrypted bank destination cannot be authenticated") from exc
            if target != str(requested_details.get("destination") or ""):
                raise RefundError("confirmed bank destination does not match the requested destination")
            _reserve_bank_reference(conn,reference,refund_id)
            evidence.update({"bank_reference": reference, "destination": target, "amount_toman": amount})
        elif decision == "rejected":
            evidence["hold_action"] = "release"
            if bank_reference:
                evidence["bank_reference"]=str(bank_reference).strip()
        else:
            evidence["hold_action"] = "retain_unknown_no_retry"

        evidence_cipher = encrypt_secret(
            json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            "hstagent/columns/v1",
        )
        ledger_id = None
        if decision == "settled":
            merchant_key, user_id = str(row[1]), int(row[2])
            balance = _wallet_balance(conn, merchant_key, user_id)
            if balance < amount:
                raise RefundFundsUnavailable("reserved wallet funds are no longer present in the ledger")
            rep_id = int(merchant_key.split(":", 1)[1]) if merchant_key.startswith("rep:") else None
            ledger_id = post_entry(
                conn, rep_id=rep_id, user_id=user_id, transaction_type="debit",
                amount=amount, balance_after=balance - amount,
                description=f"Manual bank refund {refund_id}", actor_id=reviewer_tg_id,
                business_key=f"refund:{refund_id}:wallet-debit", merchant_key=merchant_key,
                ledger_scope="wallet", order_id=str(row[0]) if row[0] is not None else None,
                operation_id=f"refund:{refund_id}:settle",
            )
            _sync_projection_cache(conn, ledger_scope="wallet", merchant_key=merchant_key, user_id=user_id)
            changed = conn.execute(
                "UPDATE wallet_refund_holds SET state='captured' WHERE hold_key=? AND state='active'",
                (hold_key,),
            )
            if changed.rowcount != 1:
                raise RefundConflict("refund hold was consumed concurrently")
        elif decision == "rejected":
            changed = conn.execute(
                "UPDATE wallet_refund_holds SET state='released' WHERE hold_key=? AND state='active'",
                (hold_key,),
            )
            if changed.rowcount != 1:
                raise RefundConflict("refund hold was consumed concurrently")

        changed = conn.execute(
            "UPDATE refund_requests SET state=?,reviewer_tg_id=?,evidence_cipher=?,settled_at=? "
            "WHERE refund_id=? AND state=?",
            (decision, reviewer_tg_id, evidence_cipher, now, refund_id,state),
        )
        if changed.rowcount != 1:
            raise RefundConflict("refund request changed before finalization")
        conn.execute("UPDATE financial_review_targets SET revision=revision+1 WHERE token=?",(target_meta["token"],))
        details = {"refund_id": refund_id, "decision": decision, "amount_toman": amount}
        conn.execute(
            "INSERT INTO audit_logs(rep_id,account_code,email,action,actor_id,actor_name,details_json,"
            "result_status,details_cipher) VALUES(NULL,'','',?,?, ?,?,'recorded',?)",
            (f"bank_refund.{decision}", reviewer_tg_id, "root-admin",
             json.dumps(details, sort_keys=True, separators=(",", ":")), evidence_cipher),
        )
        if decision == "settled" and row[0] is not None:
            order_row = conn.execute("SELECT amount_toman FROM payment_orders WHERE order_id=?", (str(row[0]),)).fetchone()
            if order_row is not None:
                cumulative = int(conn.execute("SELECT COALESCE(SUM(amount_toman),0) FROM refund_requests WHERE order_id=? AND state='settled'", (str(row[0]),)).fetchone()[0])
                from referral_reward_pipeline import reverse_for_order as _reverse_referral
                _reverse_referral(conn, order_id=str(row[0]), actor_id=reviewer_tg_id, now=now, refunded_cumulative_toman=cumulative, order_amount_toman=int(order_row[0]), source_key=f"bank-refund:{refund_id}")
        return {"refund_id": refund_id, "state": decision, "ledger_id": ledger_id,
                "hold_state": "active" if decision == "unknown" else ("captured" if decision == "settled" else "released"),
                "replayed": False}


__all__ = [
    "RefundError", "RefundConflict", "RefundUnauthorized", "RefundFundsUnavailable",
    "request_bank_refund", "finalize_bank_refund",
]
