"""Explicit root decisions for wallet-credit reversal claims."""
import json

import database
import refund_service as refunds
from financial_service import (FinancialError, InsufficientFunds, _wallet_balance,
    _sync_projection_cache, panel_reversal_blocked, post_entry, wallet_available_for_refund)


def resolve_claim(conn, *, job_key, actor_id, bot_id, nonce, decision, review_note, now):
    refunds._positive(actor_id,"actor_id")
    refunds._positive(bot_id,"bot_id")
    if type(now) is not int or now<0:
        raise ValueError("زمان بررسی معتبر نیست.")
    if actor_id!=refunds._root_admin_id():
        raise PermissionError("فقط مدیر کل می‌تواند دربارهٔ مطالبه تصمیم بگیرد.")
    if decision not in {"collect","waive"} or not isinstance(review_note,str) or not 8<=len(review_note.strip())<=1000:
        raise ValueError("تصمیم و شرح مستند معتبر لازم است.")
    with refunds._atomic(conn):
        row=conn.execute("SELECT * FROM scheduled_jobs WHERE job_key=? AND kind='financial_debt_claim'",(job_key,)).fetchone()
        if row is None:
            raise ValueError("پروندهٔ مطالبه یافت نشد.")
        payload=json.loads(row["result_json"])
        if row["state"]=="complete":
            if payload.get("resolution")!=decision:
                raise ValueError("پرونده با تصمیم دیگری بسته شده است.")
            return {"state":"complete","replayed":True}
        if row["state"]!="operator_review" or panel_reversal_blocked(conn,payload["order_id"]):
            raise FinancialError("تا تعیین نتیجهٔ عملیات مرتبط، مطالبه مسدود می‌ماند.")
        original=conn.execute("SELECT * FROM financial_ledger WHERE id=?",(payload["reversal_of"],)).fetchone()
        amount=payload["amount_toman"]
        if (original is None or original["transaction_type"]!="credit" or original["ledger_scope"]!="wallet"
            or original["order_id"]!=payload["order_id"] or original["merchant_key"]!=payload["merchant_key"]
            or original["user_id"]!=payload["user_id"] or type(amount) is not int or amount<=0):
            raise FinancialError("مطالبه با سند مبنای کیف پول تطابق ندارد.")
        reversed_amount=conn.execute("SELECT COALESCE(SUM(amount),0) FROM financial_ledger WHERE reversal_of=? AND transaction_type='debit'",(original["id"],)).fetchone()[0]
        if amount!=original["amount"]-reversed_amount:
            raise FinancialError("ماندهٔ مطالبه با برگشت‌های ثبت‌شده منطبق نیست.")
        meta=refunds.review_target(conn,"claim",job_key)
        refunds._consume_refund_nonce(conn,nonce=nonce,bot_id=bot_id,reviewer_tg_id=actor_id,refund_id=job_key,
            now=now,revision=meta["revision"],payload=refunds.decision_payload({"decision":decision,"review_note":review_note.strip()}),
            action="reversal_claim.resolve",target_type="financial_debt_claim")
        ledger_id=None
        if decision=="collect":
            merchant,user=payload["merchant_key"],payload["user_id"]
            if wallet_available_for_refund(conn,merchant,user)<amount:
                raise InsufficientFunds("ماندهٔ آزاد برای وصول کامل مطالبه کافی نیست؛ پرونده باز می‌ماند.")
            ledger_id=post_entry(conn,rep_id=original["rep_id"],user_id=user,transaction_type="debit",amount=amount,
                balance_after=_wallet_balance(conn,merchant,user)-amount,description=f"Collection of reversal claim {job_key}",
                actor_id=actor_id,business_key="claim-resolution:"+meta["token"],merchant_key=merchant,ledger_scope="wallet",
                order_id=payload["order_id"],operation_id="claim:"+meta["token"],reversal_of=original["id"])
            _sync_projection_cache(conn,ledger_scope="wallet",merchant_key=merchant,user_id=user)
        payload.update(resolution=decision,resolved_at=now,settlement_ledger_id=ledger_id)
        conn.execute("UPDATE scheduled_jobs SET state='complete',result_json=? WHERE job_key=? AND state='operator_review'",
                     (json.dumps(payload,sort_keys=True,separators=(",", ":")),job_key))
        conn.execute("UPDATE financial_review_targets SET revision=revision+1 WHERE token=?",(meta["token"],))
        prefix=f"debt-claim:order:{payload['order_id']}:ledger:"
        outstanding=conn.execute("SELECT 1 FROM scheduled_jobs WHERE kind='financial_debt_claim' AND state='operator_review' "
                                 "AND substr(job_key,1,?)=? LIMIT 1",(len(prefix),prefix)).fetchone()
        if outstanding is None:
            conn.execute("UPDATE payment_orders SET status='closed_refunded',revision=revision+1 WHERE order_id=? AND status='exception'",(payload["order_id"],))
        database._insert_audit(conn.cursor(),original["rep_id"],"","","reversal_claim_resolved",actor_id,"Root",
            {"job_key":job_key,"decision":decision,"review_note":review_note,"amount_toman":amount,"ledger_id":ledger_id},"complete")
        return {"state":"complete","replayed":False,"ledger_id":ledger_id}
