"""R102 via the private admin wizard and disposable financial fixtures."""
import asyncio
import time
from types import SimpleNamespace

import pytest

import admin_panel
import database
import rep_bot
import ui_v52
from financial_service import post_entry, _sync_projection_cache
from test_callback_confirmations import BOT, OWNER, ROOT, _select, db

NEW = 88001
NEXT = 88002


class AdminChat:
    def __init__(self, actor=ROOT, chat_type="private", bot=BOT):
        self.actor = SimpleNamespace(id=actor, full_name="Fixture Root", username="fixture")
        self.chat = SimpleNamespace(id=actor if chat_type == "private" else -500, type=chat_type)
        self.pages = []
        self.msg = SimpleNamespace(reply_text=self.render, delete=self.delete, message_thread_id=None,
                                   message_id=5, chat=self.chat)
        self.ctx = SimpleNamespace(user_data={}, bot_data={},
                                   bot=SimpleNamespace(id=bot, edit_message_text=self.render, delete_message=self.delete))

    async def render(self, text, **kwargs):
        self.pages.append(SimpleNamespace(text=text, markup=kwargs.get("reply_markup")))

    async def delete(self, *args, **kwargs):
        pass

    async def answer(self, *args, **kwargs):
        pass

    def callback(self, data):
        query = SimpleNamespace(data=data, message=self.msg, edit_message_text=self.render, answer=self.answer)
        return SimpleNamespace(callback_query=query, effective_user=self.actor, effective_chat=self.chat,
                               effective_message=self.msg)

    def prompt(self, source=OWNER):
        asyncio.run(admin_panel.handle_admin_callbacks(self.callback(f"admin:prompt_edit_user_id:{source}"), self.ctx))

    def text(self, target):
        self.msg.text = str(target)
        update = SimpleNamespace(message=self.msg, effective_user=self.actor, effective_chat=self.chat,
                                 effective_message=self.msg)
        assert asyncio.run(ui_v52.wizard_handle_text(update, self.ctx))

    def confirmation(self):
        return next(b.callback_data for row in self.pages[-1].markup.inline_keyboard for b in row
                    if b.callback_data.startswith("v52:ok:") or b.callback_data == "v52:wz:confirm")

    def confirm(self, callback):
        assert asyncio.run(rep_bot._dispatch_v52_callback(self.callback(callback), self.ctx, role="super_admin"))
        return self.pages[-1]


@pytest.fixture
def identities(db, monkeypatch):
    monkeypatch.setattr(database, "ADMIN_TELEGRAM_ID", ROOT)
    database.ensure_bot_user(ROOT, role="super_admin")
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        post_entry(conn, rep_id=None, user_id=OWNER, transaction_type="credit", amount=1000,
                   balance_after=1000, description="synthetic", actor_id=ROOT, business_key="r102-seed",
                   merchant_key="root", ledger_scope="wallet")
        _sync_projection_cache(conn, ledger_scope="wallet", merchant_key="root", user_id=OWNER)
    return db


def test_admin_id_change_with_append_only_ledger(identities):
    before = _select("SELECT * FROM financial_ledger WHERE business_key='r102-seed'")[:]
    chat = AdminChat()
    chat.prompt()
    chat.text(NEW)
    assert _select("SELECT telegram_id FROM bot_users WHERE telegram_id=?", (OWNER,))[0] == OWNER
    page = chat.confirm(chat.confirmation())
    assert _select("SELECT telegram_id FROM bot_users WHERE telegram_id=?", (NEW,)) is not None, page.text
    assert _select("SELECT * FROM financial_ledger WHERE business_key='r102-seed'")[:] == before
    assert _select("SELECT owner_tg_id FROM accounts WHERE id=303")[0] == NEW


def root_context(**changes):
    return {"actor_tg_id": ROOT, "bot_id": BOT, "chat_id": ROOT, "chat_type": "private", **changes}


def full_dump():
    with database.get_db() as conn:
        return list(conn.iterdump())


def closed_order(conn, order_id, *, purpose="digital_product_buy", rail="card_to_card", actor=OWNER):
    from quote_service import create_quote

    now = int(time.time()) - 2
    quote = create_quote(conn, actor_tg_id=actor, bot_id=BOT, merchant_key="root", purpose=purpose,
                         spec={"payer_tg_id": actor, "is_test": False}, price_edges=[],
                         amount_toman=100, now=now)
    conn.execute(
        "INSERT INTO payment_orders(order_id,quote_id,actor_tg_id,bot_id,merchant_key,purpose,"
        "payment_rail,amount_toman,status,received_toman,created_at,expires_at) "
        "VALUES(?,?,?,?,'root',?,?,100,'completed',100,?,?)",
        (order_id, quote["quote_id"], actor, BOT, purpose, rail, now, now + 1800),
    )
    return quote["quote_id"]


def closed_receipt(conn):
    import uuid
    now = int(time.time())
    quote = closed_order(conn, "r102-topup", purpose="wallet_topup")
    attempt = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO payment_attempts(attempt_id,order_id,rail,merchant_key,amount_toman,state,created_at,verified_at) "
        "VALUES(?,'r102-topup','card_to_card','root',100,'succeeded',?,?)", (attempt, now - 1, now),
    )
    rid = conn.execute(
        "INSERT INTO payment_receipts(tracking_code,user_id,role,amount_toman,receipt_photo_id,status,"
        "order_id,payment_attempt_id,bot_id,merchant_key,reviewed_by)"
        "VALUES('R102-TEST',?,'end_user',100,'synthetic-photo','approved','r102-topup',?,?,'root',?)",
        (OWNER, attempt, BOT, ROOT),
    ).lastrowid
    from payment_service import _credit_wallet_once
    ledger = _credit_wallet_once(conn, receipt_id=rid, order_id="r102-topup", user_id=OWNER, merchant_key="root",
                                 amount=100, actor_id=ROOT)
    return quote, attempt, rid, ledger


def test_two_transfers_preserve_snapshots_and_financial_replay(identities, monkeypatch):
    import registration_service
    import subscription_service
    import telegram_identity as lineage
    from financial_service import available_balance, reserve_holds
    from order_service import create_order
    from payment_service import _credit_wallet_once, approved_card_receipts, submit_receipt
    from promotion_service import post_cashback
    from referral_reward_pipeline import ensure_schema, pay, stage_purchase
    from refund_service import request_bank_refund
    from report_service import reconcile_balances
    from tier_service import is_first_purchase

    monkeypatch.setattr(database, "v52_feature_available", lambda *args: True)
    now = int(time.time())
    database.ensure_bot_user(88700)
    database.ensure_bot_user(88701)
    with database.get_db() as conn:
        default = subscription_service.ensure_default_profile(conn, OWNER, now=now)
    pid = default["profile_id"] if isinstance(default, dict) else default.profile_id
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO bot_customers(bot_id,user_tg_id,started_at) VALUES(?,?,?)", (BOT, OWNER, now))
        conn.execute("INSERT INTO user_settings(user_id,first_connect_mode) VALUES(?,1)", (OWNER,))
        conn.execute("INSERT INTO account_access_grants(account_id,grantee_tg_id,access_level,granted_by_tg_id,created_at)"
                     " VALUES(303,?,'viewer',?,?)", (OWNER, ROOT, now))
        conn.execute("INSERT INTO daily_test_usage(actor_tg_id,tehran_date,used) VALUES(?,'2030-01-01',1)", (OWNER,))
        conn.execute("UPDATE bot_users SET referred_by_user_id=? WHERE telegram_id=?", (88701, OWNER))
        quote, attempt, rid, receipt_ledger = closed_receipt(conn)
        purchase_quote = closed_order(conn, "r102-purchase", rail="wallet")
        conn.execute("INSERT INTO financial_holds(hold_id,order_id,source_key,amount_toman,state,created_at)"
                     " VALUES('r102-old-hold','r102-purchase',?,20,'captured',?)", (f"wallet:root:{OWNER}", now))
        post_entry(conn, rep_id=None, user_id=88700, transaction_type="credit", amount=600, balance_after=600,
                   description="issuer fixture", actor_id=ROOT, business_key="r102-issuer", merchant_key="root", ledger_scope="wallet")
        _sync_projection_cache(conn, ledger_scope="wallet", merchant_key="root", user_id=88700)
        cashback = post_cashback(conn, order_id="r102-purchase", amount_toman=10,
                                issuer_source_key="wallet:root:88700", actor_id=ROOT, now=now)
        ensure_schema(conn)
        assert stage_purchase(conn, OWNER, "r102-purchase")["status"] == "staged"
        # A non-zero, already posted referral reward receipt must retain its original ledger link.
        # CP0166 SVC-51: rewards pay only under a finite budget and cap.
        conn.executemany(
            "INSERT INTO system_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [("referral_budget_toman", "1000"), ("referral_reward_cap_toman", "100")])
        conn.execute("UPDATE referral_reward_intents SET amount_toman=9,state='pending' WHERE referred_user_id=?", (OWNER,))
        assert pay(OWNER, "first_purchase", order_id="r102-purchase", conn=conn)["status"] == "credited"
        conn.execute("INSERT INTO merchant_wallets(merchant_key,user_tg_id,balance_toman) VALUES('rep:202',?,0)", (OWNER,))
    with database.get_db() as conn:
        ledger_before = [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger ORDER BY id")]
        quotes_before = [tuple(row) for row in conn.execute("SELECT * FROM quotes ORDER BY quote_id")]
        profile_before = tuple(conn.execute("SELECT profile_id,token_hash,token_cipher,token_version FROM subscription_profiles"
                                            " WHERE profile_id=?", (pid,)).fetchone())

    chat = AdminChat()
    chat.prompt()
    chat.text(NEW)
    yes = chat.confirmation()
    assert "منتقل شد" in chat.confirm(yes).text
    edge = _select("SELECT old_tg_id,new_tg_id,actor_tg_id,changed_at FROM telegram_identity_transfers")
    assert edge[:3] == (OWNER, NEW, ROOT) and edge[3] >= now
    chat.prompt(NEW)
    chat.text(NEXT)
    assert "منتقل شد" in chat.confirm(chat.confirmation()).text
    assert "منتقل شد" in chat.confirm(yes).text  # replay survives the next move
    assert "r102-purchase" in asyncio.run(rep_bot._v52_begin_order(
        {"actor_tg_id": NEXT, "bot_id": BOT, "chat_id": NEXT, "chat_type": "private"}, "user", purchase_quote)).text

    with database.get_db() as conn:
        assert lineage.family(conn, NEW) == (OWNER, NEW, NEXT)
        assert lineage.current(conn, OWNER) == NEXT
        assert [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger ORDER BY id")] == ledger_before
        assert [tuple(row) for row in conn.execute("SELECT * FROM quotes ORDER BY quote_id")] == quotes_before
        assert tuple(conn.execute("SELECT profile_id,token_hash,token_cipher,token_version FROM subscription_profiles"
                                  " WHERE profile_id=?", (pid,)).fetchone()) == profile_before
        assert conn.execute("SELECT owner_tg_id FROM subscription_profiles WHERE profile_id=?", (pid,)).fetchone()[0] == NEXT
        for table, key in (("bot_customers", "user_tg_id"), ("user_settings", "user_id"),
                           ("accounts", "owner_tg_id"), ("account_access_grants", "grantee_tg_id"),
                           ("daily_test_usage", "actor_tg_id"), ("payment_receipts", "user_id"),
                           ("merchant_wallets", "user_tg_id"), ("referral_first_purchases", "user_id")):
            assert conn.execute(f"SELECT 1 FROM {table} WHERE {key}=?", (NEXT,)).fetchone()
        assert conn.execute("SELECT actor_tg_id FROM payment_orders WHERE order_id='r102-topup'").fetchone()[0] == OWNER
        assert conn.execute("SELECT reviewed_by FROM payment_receipts WHERE id=?", (rid,)).fetchone()[0] == ROOT
        for identity in (OWNER, NEW, NEXT):
            assert available_balance(conn, f"wallet:root:{identity}") == 1110
            assert not is_first_purchase(conn, identity)
            assert registration_service.reward_already_paid(conn, referrer_user_id=88701,
                                                           referred_user_id=identity, reward_type="first_purchase")
        projection = reconcile_balances(conn=conn)["source_projections"]
        family_wallets = [item for item in projection if item["source_key"].startswith("wallet:") and
                          item["source_key"].rsplit(":", 1)[-1] in {str(OWNER), str(NEW), str(NEXT)}]
        assert {p["source_key"] for p in family_wallets} == {f"wallet:root:{NEXT}", f"wallet:rep:202:{NEXT}"}
        assert all(p["state"] == "matched" for p in family_wallets)
        assert approved_card_receipts(conn, dict(conn.execute("SELECT * FROM payment_orders WHERE order_id='r102-topup'").fetchone()))[0][0] == rid
        assert reserve_holds(conn, order_id="r102-purchase", holds={f"wallet:root:{NEXT}": 20}, now=now)["replayed"]
        from financial_service import HoldConflict
        with pytest.raises(HoldConflict):
            reserve_holds(conn, order_id="r102-purchase", holds={f"wallet:root:{OWNER}": 20, f"wallet:root:{NEXT}": 20}, now=now)

        replay = submit_receipt(conn, attempt_id=attempt, actor_tg_id=NEXT, bot_id=BOT, amount_toman=100,
                                receipt_photo_id="synthetic-photo", now=now)
        assert replay["replayed"] and replay["receipt_id"] == rid
        with pytest.raises(ValueError):
            submit_receipt(conn, attempt_id=attempt, actor_tg_id=OWNER, bot_id=BOT, amount_toman=100,
                           receipt_photo_id="synthetic-photo", now=now)
        assert create_order(conn, quote_id=quote, actor_tg_id=NEXT, bot_id=BOT,
                            payment_rail="card_to_card", now=now)["replayed"]
        assert post_cashback(conn, order_id="r102-purchase", amount_toman=10, issuer_source_key="wallet:root:88700",
                             actor_id=ROOT, now=now)["wallet_ledger_id"] == cashback["wallet_ledger_id"]
        assert pay(NEW, "first_purchase", order_id="r102-purchase", conn=conn)["status"] == "already_paid"

        conn.execute("BEGIN IMMEDIATE")
        assert _credit_wallet_once(conn, receipt_id=rid, order_id="r102-topup", user_id=NEXT, merchant_key="root",
                                   amount=100, actor_id=ROOT) == receipt_ledger
        assert [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger ORDER BY id")] == ledger_before
        refund = request_bank_refund(conn, refund_id="r102-refund", merchant_key="root", user_tg_id=OWNER,
                                     requester_tg_id=NEXT, amount_toman=50, bank_details={"destination": "synthetic"},
                                     order_id="r102-topup", now=now)
        assert refund["state"] == "processing"
        assert available_balance(conn, f"wallet:root:{OWNER}") == 1060
        assert conn.execute("SELECT user_tg_id FROM refund_requests WHERE refund_id='r102-refund'").fetchone()[0] == NEXT
        from confirmation_service import create_confirmation
        from refund_service import decision_data, decision_payload, finalize_bank_refund, review_target

        details = dict(decision="settled", review_note="synthetic verified transfer", bank_reference="R102-bank",
                       destination="synthetic", amount_toman=50)
        meta = review_target(conn, "refund", "r102-refund")
        refund_nonce = create_confirmation(
            conn, actor_tg_id=ROOT, bot_id=BOT, action="refund.finalize", target_type="refund_request",
            target_id="r102-refund", expected_revision=meta["revision"],
            payload=decision_payload(decision_data(*details.values())), now=now,
        )["nonce"]
        first = finalize_bank_refund(conn, refund_id="r102-refund", reviewer_tg_id=ROOT, bot_id=BOT,
                                     nonce=refund_nonce, now=now, **details)
        replay = finalize_bank_refund(conn, refund_id="r102-refund", reviewer_tg_id=ROOT, bot_id=BOT,
                                      nonce=refund_nonce, now=now, **details)
        assert replay["replayed"] and replay["ledger_id"] == first["ledger_id"]
        assert conn.execute("SELECT user_id,actor_id FROM financial_ledger WHERE id=?",
                            (first["ledger_id"],)).fetchone()[:] == (NEXT, ROOT)
        assert [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger WHERE id<? ORDER BY id",
                                                  (first["ledger_id"],))] == ledger_before
        for sql, error in (
            ("UPDATE financial_ledger SET user_id=42", "ledger_append_only"),
            ("UPDATE quotes SET spec_json='{}'", "quote_immutable"),
            ("UPDATE subscription_profiles SET owner_tg_id=42 WHERE is_default=1", "default_profile_not_deletable"),
            ("DELETE FROM subscription_profiles WHERE is_default=1", "default_profile_not_deletable"),
            ("DELETE FROM telegram_identity_transfers", "telegram_identity_append_only"),
            (f"INSERT OR REPLACE INTO telegram_identity_transfers VALUES({OWNER},444,{ROOT},0,'x')",
             "telegram_identity_append_only"),
        ):
            import sqlite3
            with pytest.raises(sqlite3.IntegrityError, match=error):
                conn.execute(sql)
    assert database.get_user_wallet_balance(OWNER) == database.get_user_wallet_balance(NEXT) == 1060
    from profile_360 import _transactions_page
    history, _ = _transactions_page(NEXT, "admin", "0")
    assert "1,000" in history and "synthetic" in history
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="telegram_identity_retired"):
        database.ensure_bot_user(OWNER)
    with pytest.raises(PermissionError, match="بازنشسته"):
        rep_bot._onboard_v52_start(SimpleNamespace(id=OWNER, username="old", full_name="Old"), BOT)
    assert database.is_user_blocked(OWNER)
    old = AdminChat(actor=OWNER)
    start = SimpleNamespace(effective_user=old.actor, effective_chat=old.chat, message=old.msg)
    asyncio.run(rep_bot.start_cmd(start, old.ctx))
    assert "مسدود" in old.pages.pop().text
    update = old.callback("v52:orders")
    asyncio.run(rep_bot.handle_callback(update, old.ctx))
    assert not old.pages
    assert _select("SELECT COUNT(*) FROM telegram_identity_transfers")[0] == 2
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='telegram_identity_transfer'")[0] == 2


@pytest.mark.parametrize("change", ["actor", "chat", "bot", "blocked", "expired", "destination", "historical_destination"])
def test_current_confirmation_authority_is_rechecked(identities, change):
    import user_identity_transfer as transfer
    from test_callback_confirmations import OTHER_BOT

    now = int(time.time())
    token = transfer.preview(root_context(), OWNER, NEW, now=now)["nonce"]
    ctx = root_context()
    if change == "actor":
        ctx.update(actor_tg_id=OWNER, chat_id=OWNER, is_root=True)
    if change == "chat":
        ctx.update(chat_type="group", chat_id=-500)
    if change == "bot":
        ctx.update(bot_id=OTHER_BOT)
    if change == "blocked":
        database.set_user_block_status(ROOT, True)
    if change == "expired":
        now += 301
    if change == "destination":
        database.ensure_bot_user(NEW)
    if change == "historical_destination":
        with database.get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            post_entry(conn, rep_id=None, user_id=NEW, transaction_type="credit", amount=1,
                       balance_after=1, description="historical fixture", actor_id=ROOT,
                       business_key="r102-destination-history", merchant_key="root", ledger_scope="wallet")
    before = full_dump()
    with pytest.raises((PermissionError, ValueError)):
        transfer.confirm(ctx, token, now=now)
    assert full_dump() == before


def test_root_and_retired_ids_cannot_be_reused(identities):
    import user_identity_transfer as transfer

    with pytest.raises(ValueError, match="مدیر کل"):
        transfer.preview(root_context(), ROOT, NEW)
    with pytest.raises(ValueError, match="مدیر کل"):
        transfer.preview(root_context(), OWNER, ROOT)
    token = transfer.preview(root_context(), OWNER, NEW)["nonce"]
    transfer.confirm(root_context(), token)
    with pytest.raises(ValueError, match="بازنشسته"):
        transfer.preview(root_context(), NEW, OWNER)


def test_audit_failure_rolls_back_every_write_and_allows_retry(identities):
    from audit_service import AuditServiceError
    import user_identity_transfer as transfer
    from subscription_service import ensure_default_profile

    with database.get_db() as conn:
        ensure_default_profile(conn, OWNER)
        conn.execute("""CREATE TRIGGER fail_identity_audit BEFORE INSERT ON audit_logs
                        WHEN new.action='telegram_identity_transfer'
                        BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END""")
    token = transfer.preview(root_context(), OWNER, NEW)["nonce"]
    before = full_dump()
    with pytest.raises(AuditServiceError, match="could not be recorded"):
        transfer.confirm(root_context(), token)
    assert full_dump() == before
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_identity_audit")
    assert not transfer.confirm(root_context(), token)["replayed"]
    assert transfer.confirm(root_context(), token)["replayed"]


def test_two_destinations_one_winner(identities):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import user_identity_transfer as transfer

    tokens = [transfer.preview(root_context(), OWNER, candidate)["nonce"] for candidate in (NEW, NEXT)]
    ready = Barrier(2)

    def confirm(token):
        ready.wait(timeout=5)
        try:
            return transfer.confirm(root_context(), token)["new_id"]
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(confirm, tokens))
    assert outcomes.count(None) == 1
    winner = next(outcome for outcome in outcomes if outcome is not None)
    assert _select("SELECT old_tg_id,new_tg_id FROM telegram_identity_transfers")[:] == (OWNER, winner)
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='telegram_identity_transfer'")[0] == 1


def seed_blocker(conn, case, now):
    import uuid
    from confirmation_service import create_confirmation

    if case in {"order", "hold", "delivery", "external_delivery", "job", "attempt", "deferred"}:
        closed_order(conn, "r102-open-fixture", purpose="wallet_topup")
    if case == "order":
        conn.execute("UPDATE payment_orders SET status='pending_review' WHERE order_id='r102-open-fixture'")
    elif case == "receipt":
        conn.execute("INSERT INTO payment_receipts(tracking_code,user_id,role,amount_toman,status) "
                     "VALUES('R102-PENDING',?,'end_user',50,'pending')", (OWNER,))
    elif case == "attempt":
        conn.execute("INSERT INTO payment_attempts(attempt_id,order_id,rail,merchant_key,amount_toman,state,created_at) "
                     "VALUES(?,'r102-open-fixture','card_to_card','root',100,'submitted',?)", (str(uuid.uuid4()), now))
    elif case == "intent":
        conn.execute("INSERT INTO user_action_intents(intent_id,user_id,action_type,plan_code,plan_name,gb,days,amount,status,expires_at) "
                     "VALUES('R102-open',?,'renew','fixture','fixture',1,30,50,'processing',?)", (OWNER, now + 600))
    elif case == "operator_intent":
        conn.execute("INSERT INTO account_renewal_confirmations(intent_id,actor_id,actor_role,account_code,"
                     "account_email,plan_code,plan_name,gb,days,amount,status,expires_at) "
                     "SELECT 'R102-open',?,'super_admin',UPPER(account_code),'fixture','fixture',"
                     "'fixture',1,30,50,'processing',? FROM accounts WHERE id=303", (ROOT, now + 600))
    elif case == "confirmation":
        create_confirmation(conn, actor_tg_id=ROOT, bot_id=BOT, action="account.adjust", target_type="account",
                            target_id=303, expected_revision=1, payload={}, now=now)
    elif case == "hold":
        conn.execute("INSERT INTO financial_holds(hold_id,order_id,source_key,amount_toman,state,created_at) "
                     "VALUES('r102-active','r102-open-fixture',?,50,'active',?)", (f"wallet:root:{OWNER}", now))
    elif case == "lock":
        conn.execute("INSERT INTO operation_locks(lock_key,token,expires_at) VALUES('account:303','fixture',?)", (now + 300,))
    elif case in {"dispatching", "needs_reconciliation"}:
        conn.execute("INSERT INTO panels(id,panel_code,name,panel_type,raw_url) "
                     "VALUES(9,'fixture','Fixture','3x-ui','https://panel.invalid')")
        conn.execute("INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,request_cipher,"
                     "expected_effect_json,state,lock_key,lock_token,idempotency_key,created_at,updated_at) "
                     "VALUES('r102-op',?,?,303,9,'renew_client','fixture','{}',?,'account:303','token','r102-key',?,?)",
                     (ROOT, BOT, case, now, now))
    elif case in {"delivery", "external_delivery"}:
        from outbox_service import enqueue_delivery
        from paid_goods import EVENT_PREFIX, PURPOSE, RESOURCE
        enqueue_delivery(conn, event_key=EVENT_PREFIX + "r102-open-fixture", bot_id=BOT,
                         chat_id=OWNER if case == "delivery" else -500, thread_id=None,
                         purpose=PURPOSE, resource_type=RESOURCE, resource_id="r102-open-fixture")
    elif case == "deferred":
        conn.execute("INSERT INTO goods_fulfillments(order_id,state) VALUES('r102-open-fixture','ready')")
    elif case == "job":
        conn.execute("INSERT INTO scheduled_jobs(job_key,kind,due_at,state,result_json) "
                     """VALUES('r102-job','finalize_promotions',?,'pending','{"order_id":"r102-open-fixture"}')""", (now,))


@pytest.mark.parametrize("case", ["order", "receipt", "attempt", "intent", "operator_intent", "confirmation",
                                  "hold", "lock", "dispatching", "needs_reconciliation",
                                  "delivery", "external_delivery", "deferred", "job", "expiry_job"])
def test_open_operation_blocks_inside_transaction(identities, case):
    import user_identity_transfer as transfer

    now = int(time.time())
    token = transfer.preview(root_context(), OWNER, NEW, now=now)["nonce"]
    with database.get_db() as conn:
        if case == "expiry_job":
            from scheduler_service import claim_period_job, tehran_period
            period, _, _ = tehran_period(now)
            assert claim_period_job(conn, kind="expiry_warning", target=303, period=period, due_at=now, now=now)
        else:
            conn.execute("BEGIN IMMEDIATE")
            seed_blocker(conn, case, now)
    before = full_dump()
    with pytest.raises(ValueError, match="تعیین تکلیف"):
        transfer.confirm(root_context(), token, now=now)
    assert full_dump() == before
    with pytest.raises(ValueError, match="تعیین تکلیف"):
        transfer.preview(root_context(), OWNER, NEW, now=now)
    assert full_dump() == before


def test_normal_expiry_then_fresh_preview_can_move(identities):
    from order_service import expire_unpaid_orders
    import user_identity_transfer as transfer

    now = int(time.time())
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        closed_order(conn, "r102-expiry", purpose="wallet_topup")
        conn.execute("UPDATE payment_orders SET status='awaiting_payment',expires_at=? WHERE order_id='r102-expiry'",
                     (now-1,))
    with pytest.raises(ValueError, match="سفارش باز"):
        transfer.preview(root_context(), OWNER, NEW, now=now)
    with database.get_db() as conn:
        expire_unpaid_orders(conn, now=now)
    assert _select("SELECT status FROM payment_orders WHERE order_id='r102-expiry'")[0] == "expired"
    yes = transfer.preview(root_context(), OWNER, NEW, now=now)
    assert not transfer.confirm(root_context(), yes["nonce"], now=now)["replayed"]


def test_restored_pre_lineage_schema_upgrades_without_changing_migrations(identities, tmp_path, monkeypatch):
    import sqlite3
    import telegram_identity as lineage
    import user_identity_transfer as transfer

    snapshot = tmp_path / "r102-restored.sqlite3"
    with database.get_db() as conn, sqlite3.connect(snapshot) as dst:
        assert not lineage.has_lineage(conn)
        migrations = [tuple(row) for row in conn.execute("SELECT * FROM schema_migrations")]
        ledger = [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger")]
        conn.backup(dst)
    monkeypatch.setattr(database, "DB_PATH", snapshot)
    data = transfer.preview(root_context(), OWNER, NEW)
    transfer.confirm(root_context(), data["nonce"])
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        lineage.ensure_schema(conn)
        lineage.ensure_schema(conn)
        assert [tuple(row) for row in conn.execute("SELECT * FROM schema_migrations")] == migrations
        assert [tuple(row) for row in conn.execute("SELECT * FROM financial_ledger")] == ledger
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None


def test_cancelled_durable_wizard_cannot_write(identities):
    chat = AdminChat()
    chat.prompt()
    chat.text(NEW)
    yes = chat.confirmation()
    no = yes.replace("v52:ok:", "v52:no:")
    chat.confirm(no)
    chat.confirm(yes)
    assert _select("SELECT COUNT(*) FROM telegram_identity_transfers")[0] == 0
    assert _select("SELECT owner_tg_id FROM accounts WHERE id=303")[0] == OWNER
