"""Durable, frozen referral entitlements; wallet posting is replay-safe."""
from contextlib import nullcontext
import json
import logging
import time

from telegram_identity import current, family, placeholders

logger = logging.getLogger(__name__)


def ensure_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS referral_legacy_debits(intent_id TEXT PRIMARY KEY,ledger_id INTEGER NOT NULL UNIQUE)")
    conn.execute("CREATE TABLE IF NOT EXISTS referral_reward_intents("
                 "referred_user_id INTEGER NOT NULL,reward_type TEXT NOT NULL,referrer_user_id INTEGER NOT NULL,"
                 "amount_toman INTEGER NOT NULL CHECK(amount_toman>=0),order_id TEXT,actor_id INTEGER NOT NULL,"
                 "state TEXT NOT NULL CHECK(state IN ('pending','paid','disabled')),"
                 "attempts INTEGER NOT NULL DEFAULT 0,next_attempt_at INTEGER NOT NULL DEFAULT 0,"
                 "PRIMARY KEY(referred_user_id,reward_type))")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(referral_reward_intents)")}
    for name in ("attempts", "next_attempt_at"):
        if name not in columns:
            conn.execute(f"ALTER TABLE referral_reward_intents ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE TABLE IF NOT EXISTS referral_first_purchases("
                 "user_id INTEGER PRIMARY KEY,order_id TEXT NOT NULL,source TEXT NOT NULL,"
                 "amount_toman INTEGER NOT NULL,eligible INTEGER NOT NULL CHECK(eligible IN (0,1)))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_referral_reward_due ON referral_reward_intents(state,next_attempt_at)")


def reward_budget(conn):
    """Finite referral budget/caps from settings (CP0166 SVC-51).

    Safe default: rewards are disabled unless BOTH a finite total budget
    (``referral_budget_toman``) and a per-reward cap
    (``referral_reward_cap_toman``) are configured.  An optional
    per-referrer cap (``referral_referrer_cap_toman``) further bounds one
    referrer.  Budget is total program spend (paid + pending reservations).
    """
    import registration_service as reg
    budget = reg._int_setting(conn, "referral_budget_toman", 0)
    cap = reg._int_setting(conn, "referral_reward_cap_toman", 0)
    referrer_cap = reg._int_setting(conn, "referral_referrer_cap_toman", 0)
    return {"budget_toman": max(budget, 0), "cap_toman": max(cap, 0),
            "referrer_cap_toman": max(referrer_cap, 0),
            "enabled": budget > 0 and cap > 0}


def _budget_spent(conn, *, referrer=None, states=("paid", "pending")):
    ensure_schema(conn)
    marks = ",".join("?" for _ in states)
    query = (f"SELECT COALESCE(SUM(amount_toman),0) FROM referral_reward_intents "
             f"WHERE state IN ({marks})")
    params = list(states)
    if referrer is not None:
        query += " AND referrer_user_id=?"
        params.append(referrer)
    return int(conn.execute(query, params).fetchone()[0])


def _stage(conn,user_id,kind,amount,order_id,actor_id):
    import registration_service as reg
    user_id = current(conn, user_id)
    referrer = current(conn, reg.referral_of(conn, user_id))
    if not referrer or referrer==user_id:
        return None
    policy = reward_budget(conn)
    amount = min(int(amount), policy["cap_toman"]) if policy["enabled"] else int(amount)
    state = "disabled"
    if amount > 0 and policy["enabled"]:
        if _budget_spent(conn) + amount <= policy["budget_toman"] and (
                not policy["referrer_cap_toman"]
                or _budget_spent(conn, referrer=referrer) + amount
                <= policy["referrer_cap_toman"]):
            state = "pending"
    conn.execute("INSERT INTO referral_reward_intents(referred_user_id,reward_type,referrer_user_id,amount_toman,order_id,actor_id,state) "
                 "VALUES(?,?,?,?,?,?,?) ON CONFLICT(referred_user_id,reward_type) DO NOTHING",
                 (user_id,kind,referrer,amount,order_id,actor_id or user_id,state))
    return conn.execute("SELECT * FROM referral_reward_intents WHERE referred_user_id=? AND reward_type=?",(user_id,kind)).fetchone()


def stage_signup(conn,user_id,*,actor_id=0):
    """Freeze the entitlement inside the admission decision transaction."""
    import registration_service as reg
    ensure_schema(conn)
    user_id = current(conn, user_id)
    row=conn.execute("SELECT registration_status FROM bot_users WHERE telegram_id=?",(user_id,)).fetchone()
    if row is None or row[0]!="approved":
        return None
    return _stage(conn,user_id,"signup",reg.reward_plan(conn)["signup_bonus"],None,actor_id)


def _candidate(conn,user_id,order_id):
    import registration_service as reg
    from tier_service import _test_marker
    row=conn.execute("SELECT o.amount_toman,o.status,o.purpose,o.actor_tg_id,q.spec_json,q.account_id "
                     "FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id WHERE o.order_id=?",(str(order_id),)).fetchone() if reg._table_exists(conn,"payment_orders") else None
    if row:
        if row[1]!="completed" or row[2] not in {"vpn_buy","vpn_renew","vpn_addon","digital_product_buy"} or int(row[0])<=0:
            raise reg.RegistrationError("خرید هنوز با موفقیت تکمیل نشده است.")
        payload=json.loads(row[4]);spec=payload.get("spec",payload)
        if current(conn, int(spec.get("payer_tg_id",payload.get("payer_tg_id",row[3])))) != user_id:
            raise reg.RegistrationError("خرید متعلق به این پرداخت‌کننده نیست.")
        marker = _test_marker(row[4])
        if marker is True:
            return None
        if row[5] is not None:
            account=conn.execute("SELECT is_test FROM accounts WHERE id=?",(row[5],)).fetchone()
            if account is None or account[0]:
                return None
        elif marker is not False and row[2] != "digital_product_buy":
            return None
        return "order",int(row[0])
    users = family(conn, user_id)
    legacy=conn.execute("SELECT amount,account_code,account_email FROM user_action_intents "
                        f"WHERE intent_id=? AND user_id IN ({placeholders(users)}) AND status='succeeded' AND amount>0",
                        (str(order_id), *users)).fetchone() if reg._table_exists(conn,"user_action_intents") else None
    if not legacy:
        raise reg.RegistrationError("سابقهٔ خرید موفق قابل تأیید نیست.")
    if "is_test" not in {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}:
        # Older schemas cannot prove a paid account was non-test. Preserve the
        # successful action, but do not manufacture referral eligibility.
        return None
    account=conn.execute("SELECT is_test FROM accounts WHERE account_code=? AND email=? AND owner_tg_id=?",
                         (legacy[1],legacy[2],user_id)).fetchall()
    if len(account)!=1 or account[0][0]:
        return None
    return "legacy",int(legacy[0])


def stage_purchase(conn,user_id,order_id,*,actor_id=0):
    """Remember the first real purchase even when its reward is disabled."""
    import registration_service as reg
    from tier_service import is_first_purchase
    ensure_schema(conn)
    user_id = current(conn, user_id)
    candidate=_candidate(conn,user_id,order_id)
    if candidate is None:
        return {"status":"test_purchase"}
    source,amount=candidate
    first=conn.execute("SELECT order_id,eligible FROM referral_first_purchases WHERE user_id=?",(user_id,)).fetchone()
    if first is None:
        eligible=is_first_purchase(conn,user_id,exclude_order_id=str(order_id) if source=="order" else None,
                                   exclude_legacy_ref=str(order_id) if source=="legacy" else None)
        conn.execute("INSERT INTO referral_first_purchases VALUES(?,?,?,?,?)",(user_id,str(order_id),source,amount,int(eligible)))
        first=(str(order_id),int(eligible))
        if eligible:
            plan=reg.reward_plan(conn,order_amount=amount)
            reward=plan["first_purchase_bonus"]+plan["purchase_amount"]
            _stage(conn,user_id,"first_purchase",reward,str(order_id),actor_id)
    if first[0]!=str(order_id) or not first[1]:
        return {"status":"not_first_purchase"}
    return {"status":"staged","amount_toman":amount}


def pay(user_id,kind,*,actor_id=0,order_id=None,order_amount=None,conn=None):
    """Post a frozen entitlement and its receipt together, including replays."""
    import database
    import registration_service as reg
    from operation_service import _atomic
    if kind not in {"signup", "first_purchase"}:
        raise reg.RegistrationError("نوع پاداش معتبر نیست.")
    with (database.get_db() if conn is None else nullcontext(conn)) as db,_atomic(db):
        ensure_schema(db)
        user_id = current(db, user_id)
        frozen=db.execute("SELECT * FROM referral_reward_intents WHERE referred_user_id=? AND reward_type=?",(user_id,kind)).fetchone()
        if frozen is not None and kind=="first_purchase":
            if str(order_id)!=frozen["order_id"]:
                return {"status":"not_first_purchase"}
            first=db.execute("SELECT amount_toman FROM referral_first_purchases WHERE user_id=?",(user_id,)).fetchone()
            if order_amount is not None and (first is None or int(order_amount)!=first[0]):
                raise reg.RegistrationError("مبلغ پاداش باید از مبلغ واقعی خرید محاسبه شود.")
        elif kind=="signup":
            stage_signup(db,user_id,actor_id=actor_id)
        else:
            candidate=_candidate(db,user_id,order_id)
            if candidate and order_amount is not None and int(order_amount)!=candidate[1]:
                raise reg.RegistrationError("مبلغ پاداش باید از مبلغ واقعی خرید محاسبه شود.")
            result=stage_purchase(db,user_id,order_id,actor_id=actor_id)
            if result["status"]!="staged":
                return result
        intent=db.execute("SELECT * FROM referral_reward_intents WHERE referred_user_id=? AND reward_type=?",(user_id,kind)).fetchone()
        if intent is None:
            return {"status":"no_referrer"}
        if intent["state"]=="disabled":
            return {"status":"disabled","referrer_user_id":intent["referrer_user_id"]}
        policy = reward_budget(db)
        if not policy["enabled"] or intent["amount_toman"] > policy["cap_toman"] or (
                _budget_spent(db, states=("paid",)) + intent["amount_toman"]
                > policy["budget_toman"]):
            db.execute("UPDATE referral_reward_intents SET state='disabled' "
                       "WHERE referred_user_id=? AND reward_type=? AND state='pending'",
                       (user_id,kind))
            return {"status":"disabled","reason":"referral_budget_or_cap",
                    "referrer_user_id":intent["referrer_user_id"]}
        result=database.credit_referral_reward(intent["referrer_user_id"],user_id,kind,intent["amount_toman"],
            "Referral program reward",order_id=intent["order_id"],actor_id=intent["actor_id"],conn=db)
        db.execute("UPDATE referral_reward_intents SET state='paid' WHERE referred_user_id=? AND reward_type=?",(user_id,kind))
        return {**result,"referrer_user_id":intent["referrer_user_id"]}


def process_pending(*, limit=20, now=None):
    """Retry bounded due work; failed recipients cannot starve the next page."""
    import database
    from operation_service import _atomic
    timestamp = int(time.time()) if now is None else int(now)
    with database.get_db() as conn, _atomic(conn):
        ensure_schema(conn)
        rows=conn.execute("SELECT referred_user_id,reward_type,order_id FROM referral_reward_intents "
                          "WHERE state='pending' AND next_attempt_at<=? "
                          "ORDER BY next_attempt_at,referred_user_id,reward_type LIMIT ?",
                          (timestamp,max(1,min(int(limit),100)))).fetchall()
    for user,kind,order in rows:
        try:
            pay(user,kind,order_id=order)
        except Exception as exc:
            logger.warning("Referral entitlement remains pending: %s",type(exc).__name__)
            with database.get_db() as conn, _atomic(conn):
                conn.execute("UPDATE referral_reward_intents SET next_attempt_at=?+MIN(3600,60*(1<<MIN(attempts,6))),"
                             "attempts=attempts+1 WHERE referred_user_id=? AND reward_type=? AND state='pending'",
                             (timestamp,user,kind))
