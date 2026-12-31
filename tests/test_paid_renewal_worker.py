"""Exercise a paid card renewal from Telegram through the real XUI adapter."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time
from types import SimpleNamespace

import pytest

import database
from checkout_ui import display_reference
import paid_renewal
import paid_renewal_delivery
import rep_bot
from confirmation_service import create_confirmation
from crypto_store import encrypt_secret
from payment_service import ReviewConflict, approve_order_receipt, submit_receipt
from test_account_rotation_worker import Panel, ProcessInterrupted
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _button, _press, _select, db


class RenewalPanel(Panel):
    version = "v3.13.0"
    resets = 0
    interrupt_reset = False
    partial_addon = False
    separate_traffic = False
    disagree_after_update = False
    delay_released = False
    saved_before = None
    reads_after_update = 0
    renewal_payloads = None

    async def request(self, method, url, **kwargs):
        if method == "GET" and url.endswith("/server/status"):
            return self._response({"panelVersion": self.version})
        if method == "POST" and "/clients/resetTraffic/" in url:
            self.resets += 1
            self.client["traffic"] = {"up": 0, "down": 0}
            if self.interrupt_reset:
                raise ProcessInterrupted
            return self._response(None)
        if method == "GET" and "/clients/traffic/" in url:
            return self._response(dict(self.client["traffic"]))
        if method == "POST" and url.endswith("/clients/bulkAdjust"):
            if self.disagree_after_update:
                self.saved_before = dict(self.client)
            payload = kwargs["json"]
            assert payload["emails"] == [self.client["email"]]
            self.writes += 1
            self.client["totalGB"] += payload["addBytes"]
            if not self.partial_addon:
                self.client["expiryTime"] += payload["addDays"] * 86_400_000
            if self.interrupt:
                raise ProcessInterrupted
            return self._response(None)
        if method == "POST" and "/clients/update/" in url:
            if self.renewal_payloads is not None:
                self.renewal_payloads.append(dict(kwargs["json"]))
            if self.disagree_after_update:
                self.saved_before = dict(self.client)
        response = await super().request(method, url, **kwargs)
        if method == "GET" and "/clients/get/" in url:
            record = response.json()["obj"]
            if self.saved_before is not None and not self.delay_released:
                self.reads_after_update += 1
                if self.reads_after_update > 1:
                    record.update(self.saved_before)
            if self.separate_traffic:
                del record["traffic"]
                return self._response({"client": record, "inboundIds": record.pop("inboundIds")})
            return self._response(record)
        return response


@pytest.fixture
def panel(db, monkeypatch):
    transport = RenewalPanel()
    # Existing immediate-renewal tests explicitly use a critical time window.
    transport.client["expiryTime"] = (int(time.time()) + 5 * 86400) * 1000
    database.set_setting("reserve_lead_sec", 6 * 86400)
    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'admin')", (ROOT,))
        conn.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?",
                     (encrypt_secret("offline-telegram-token", "hstagent/columns/v1"), BOT))
        conn.execute(
            "INSERT INTO panels(id,panel_code,name,panel_type,raw_url,auth_cipher) "
            "VALUES(9,'fixture','Fixture','3x-ui','https://p.example.invalid/panel/api-docs',?)",
            (encrypt_secret("synthetic-panel-bearer", "hstagent/columns/v1"),),
        )
        conn.execute("UPDATE accounts SET panel_id=9 WHERE id=303")
        conn.execute(
            "INSERT INTO bank_cards(id,merchant_key,card_number_cipher,card_holder,bank_name,"
            "target_scope,priority,daily_limit_toman,is_active) "
            "VALUES(1,'root',?,'Fixture','Fixture','all',1,0,1)",
            (encrypt_secret("4111111111111111", "hstagent/columns/v1"),),
        )
    monkeypatch.setattr("requests.Session", lambda: transport)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: True)
    return transport


def _approve(*, change=None):
    preview = _press("v52:renew:303:20gb_30d")
    assert "پیش از تمدید" in preview.text and "پس از تمدید" in preview.text, preview.text
    return _approve_card(_press(_button(preview, "v52:order:")), change=change)


def _approve_card(preview, *, change=None, bot=BOT):
    card = _button(preview, "v52:pay:")
    _press(card, bot=bot)
    order = _select("SELECT o.*,q.spec_json FROM payment_orders o JOIN quotes q USING(quote_id)")
    attempt = _select("SELECT attempt_id FROM payment_attempts")
    now = int(time.time()) + 1
    with database.get_db() as conn:
        receipt = submit_receipt(
            conn, attempt_id=attempt["attempt_id"], actor_tg_id=OWNER, bot_id=bot,
            amount_toman=order["amount_toman"], receipt_photo_id="offline-receipt", now=now,
        )
        conn.execute("BEGIN IMMEDIATE")
        nonce = create_confirmation(
            conn, actor_tg_id=ROOT, bot_id=bot, action="receipt.approve", target_type="receipt",
            target_id=receipt["receipt_id"], expected_revision=1, payload={}, now=now,
        )
    args = {"receipt_id": receipt["receipt_id"], "reviewer_tg_id": ROOT, "bot_id": bot,
            "nonce": nonce["nonce"], "now": now + 1}
    with database.get_db() as conn:
        assert approve_order_receipt(conn, **args)["status"] == "accepted"
    with database.get_db() as conn:
        with pytest.raises(ReviewConflict):
            approve_order_receipt(conn, **args)
    if change is not None:
        change()
    return json.loads(order["spec_json"])["spec"].get("after"), now + 3600


def _addon_preview(kind, quantity, *, bot=BOT):
    picker = _press("v52:addon:303", bot=bot)
    choice = _button(picker, f"v52:addon:303:{kind}")
    assert "عدد صحیح" in _press(choice, bot=bot).text
    pages = []

    async def reply(text, **kwargs):
        pages.append(SimpleNamespace(text=text, markup=kwargs["reply_markup"]))

    update = SimpleNamespace(
        message=SimpleNamespace(text=str(quantity), reply_text=reply),
        effective_user=SimpleNamespace(id=OWNER),
        effective_chat=SimpleNamespace(id=OWNER, type="private"),
    )
    context = SimpleNamespace(bot=SimpleNamespace(id=bot), user_data={}, bot_data={})
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    assert "پس از افزونه" in pages[-1].text, pages[-1].text
    return pages[-1]


def _approve_addon(kind, quantity, *, bot=BOT):
    callback = _button(_addon_preview(kind, quantity, bot=bot), "v52:order:")
    order = _press(callback, bot=bot)
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    assert order_id not in _press(callback, bot=bot, actor=102).text
    return _approve_card(order, bot=bot)


def _state():
    return (
        _select("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'")[0],
        _select("SELECT status FROM payment_orders")[0],
        _select("SELECT state FROM panel_operations")[0],
    )


def test_approved_card_order_uses_frozen_target_after_quote_ttl(panel):
    expected, now = _approve()
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert panel.writes == panel.resets == 0
    paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == panel.resets == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 1
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_holds")[0] == 0
    assert _select("SELECT status FROM payment_receipts")[0] == "approved"
    assert tuple(_select("SELECT total_gb,expiry_time FROM accounts WHERE id=303")) == (
        expected["quota_bytes"] / 1024**3, expected["expires_at"] * 1000,
    )
    assert "تکمیل شده" in _press("v52:orders").text


def test_successful_panel_write_survives_worker_interruption(panel):
    expected, now = _approve()
    panel.interrupt = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    paid_renewal.process_pending(clock=lambda: now + 120)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == panel.resets == 1
    assert panel.client["expiryTime"] == expected["expires_at"] * 1000


def test_database_failure_after_response_replays_finalizing_without_panel(panel):
    _, now = _approve()
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER fail_notice BEFORE INSERT ON delivery_outbox WHEN NEW.purpose='panel_operation_result' "
            "BEGIN SELECT RAISE(ABORT,'interrupted finalization'); END"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    assert _select("SELECT lease_until FROM panel_operations")[0] is None
    assert _select("SELECT outcome FROM operation_attempts")[0] == "success"
    assert _select("SELECT revision FROM accounts WHERE id=303")[0] == 1
    before = (panel.reads, panel.writes, panel.resets)
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_notice")
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert (panel.reads, panel.writes, panel.resets) == before


def test_proven_no_write_compensation_is_atomic_and_replayed_once(panel):
    def drift():
        # Directional semantics: used-traffic growth alone is legitimate;
        # a quota change is a non-directional snapshot drift.
        panel.client["totalGB"] += 1

    _, now = _approve(change=drift)
    with database.get_db() as conn:
        conn.execute(
            "CREATE TRIGGER fail_compensation_notice BEFORE INSERT ON delivery_outbox "
            "WHEN NEW.purpose='panel_operation_result' "
            "BEGIN SELECT RAISE(ABORT,'interrupted compensation'); END"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    assert _select("SELECT outcome FROM operation_attempts")[0] == "definite_failure"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_compensation_notice")
    reads = panel.reads
    paid_renewal.process_pending(clock=lambda: now + 1)
    paid_renewal.process_pending(clock=lambda: now + 2)
    assert _state() == ("complete", "closed_refunded", "definite_failure")
    assert _select("SELECT status FROM payment_receipts")[0] == "approved"
    amount = _select("SELECT amount_toman FROM payment_orders")[0]
    assert tuple(_select("SELECT COUNT(*),SUM(amount),merchant_key,user_id FROM financial_ledger")) == (
        1, amount, "root", OWNER,
    )
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 1
    assert panel.reads == reads
    assert panel.writes == panel.resets == 0


def test_proven_addon_failure_credits_only_the_selling_rep_wallet(panel, monkeypatch):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    rep_token = "offline-representative-bot-token"
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202,token_cipher=? WHERE bot_id=?",
                     (encrypt_secret(rep_token, "hstagent/columns/v1"), OTHER_BOT))
        conn.execute("UPDATE accounts SET seller_key='rep:202' WHERE id=303")
        conn.execute("UPDATE bank_cards SET merchant_key='rep:202' WHERE id=1")
        # Upstream price chain requires exactly one active parent edge.
        conn.execute(
            "INSERT INTO rep_edges(parent_key,child_rep_id,billing_mode,active,started_at) "
            "VALUES('root',202,'credit',1,?)", (int(time.time()),))
    _, now = _approve_addon("gib", 2, bot=OTHER_BOT)
    panel.client["totalGB"] += 1
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("complete", "closed_refunded", "definite_failure")
    assert tuple(_select("SELECT merchant_key,user_tg_id,balance_toman FROM merchant_wallets")) == ("rep:202", OWNER, 36000)
    assert _select("SELECT balance_toman FROM user_wallets WHERE user_id=?", (OWNER,))[0] == 0
    assert panel.writes == panel.resets == 0
    messages = []

    async def send_message(*, chat_id, text):
        messages.append((chat_id, text))
        return SimpleNamespace(message_id=74)

    primary = SimpleNamespace(id=BOT, token="offline-telegram-token", send_message=send_message)
    seller = SimpleNamespace(id=OTHER_BOT, token=rep_token, send_message=send_message)
    asyncio.run(paid_renewal_delivery.deliver_pending(primary, clock=lambda: now))
    assert not messages
    asyncio.run(paid_renewal_delivery.deliver_pending(seller, clock=lambda: now))
    asyncio.run(paid_renewal_delivery.deliver_pending(seller, clock=lambda: now + 1))
    # Buyer refund notice + SVC-10 seller failure notice (no config/account).
    assert len(messages) == 2 and messages[0][0] == OWNER and "همان فروشنده" in messages[0][1]
    assert messages[1][0] != OWNER and "کانفیگ" in messages[1][1]


@pytest.mark.parametrize("kind,expiry_mode", [("gib", "future"), ("day", "future"), ("gib", "on_hold"), ("gib", "expired")])
def test_paid_addon_preserves_usage_other_terms_and_identity(panel, kind, expiry_mode):
    if expiry_mode != "future":
        expiry_ms = -172_800_000 if expiry_mode == "on_hold" else (int(time.time()) - 3600) * 1000
        panel.client["expiryTime"] = expiry_ms
        with database.get_db() as conn:
            conn.execute("UPDATE accounts SET expiry_time=? WHERE id=303", (expiry_ms,))
        callbacks = [button.callback_data for row in _press("v52:addon:303").markup.inline_keyboard for button in row]
        assert "v52:addon:303:day" not in callbacks
        if expiry_mode == "expired":
            # SVC-58 fail-closed: an expired account gets no one-dimensional
            # addon at all; renewal is the only path, and no order is made.
            assert "v52:addon:303:gib" not in callbacks
            assert _select("SELECT COUNT(*) FROM payment_orders")[0] == 0
            assert panel.writes == 0
            return
    before = dict(panel.client)
    target, now = _approve_addon(kind, 2)
    assert tuple(_select("SELECT purpose,amount_toman FROM payment_orders")) == (
        "vpn_addon", (18000 if kind == "gib" else 8000) * 2,
    )
    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [workers.submit(paid_renewal.process_pending, clock=lambda: now) for _ in range(2)]
        for task in tasks:
            task.result(timeout=5)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == 1 and panel.resets == 0
    assert panel.client["totalGB"] == target["quota_bytes"]
    assert panel.client["expiryTime"] == (before["expiryTime"] if kind == "gib" else target["expires_at"] * 1000)
    assert _select("SELECT expiry_time FROM accounts WHERE id=303")[0] == panel.client["expiryTime"]
    for key in ("traffic", "subId", "id", "enable"):
        assert panel.client[key] == before[key]
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0


@pytest.mark.parametrize("partial", [False, True])
def test_addon_interruption_reconciles_only_complete_effect(panel, partial):
    _, now = _approve_addon("day", 2)
    panel.partial_addon = partial
    panel.interrupt = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "dispatching")
    paid_renewal.process_pending(clock=lambda: now + 120)
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == (("running", "accepted", "needs_reconciliation") if partial else (
        "complete", "completed", "succeeded",
    ))
    assert panel.writes == 1 and panel.resets == 0
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == (0 if partial else 1)


@pytest.mark.parametrize("times_out", [False, True])
def test_notice_uses_matching_bot_and_is_never_resent_after_ambiguous_response(panel, monkeypatch, times_out):
    monkeypatch.setattr("outbox_worker._default_rate_delay", lambda *_: 0)
    _, now = _approve()
    paid_renewal.process_pending(clock=lambda: now)
    messages = []

    async def send_message(*, chat_id, text):
        messages.append((chat_id, text))
        if times_out:
            raise TimeoutError
        return SimpleNamespace(message_id=73)

    bot = SimpleNamespace(id=BOT, token="offline-telegram-token", send_message=send_message)
    another = SimpleNamespace(id=9010, token=bot.token, send_message=send_message)
    asyncio.run(paid_renewal_delivery.deliver_pending(another, clock=lambda: now))
    assert not messages
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now))
    asyncio.run(paid_renewal_delivery.deliver_pending(bot, clock=lambda: now + 90))
    order_id = _select("SELECT order_id FROM payment_orders")[0]
    assert messages == [(OWNER, f"تمدید سفارش {display_reference('S', order_id)} تکمیل شد.")]
    assert tuple(_select("SELECT state,message_id FROM delivery_outbox")) == (
        ("delivery_unknown", None) if times_out else ("sent", 73)
    )
    assert _state() == ("complete", "completed", "succeeded")


def test_competing_workers_dispatch_same_order_once(panel):
    _, now = _approve()
    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [workers.submit(paid_renewal.process_pending, clock=lambda: now) for _ in range(2)]
        for task in tasks:
            task.result(timeout=5)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == panel.resets == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1


def test_interruption_after_only_the_reset_keeps_order_unresolved(panel):
    _, now = _approve()
    panel.interrupt_reset = True
    with pytest.raises(ProcessInterrupted):
        paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 120)
    paid_renewal.process_pending(clock=lambda: now + 151)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert panel.resets == 1 and panel.writes == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 0


def test_card_order_with_conflicting_wallet_hold_is_not_dispatched(panel):
    _, now = _approve()
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO financial_holds(hold_id,order_id,source_key,amount_toman,state,created_at,expires_at) "
            "SELECT 'conflicting',order_id,'wallet:root:101',100,'active',created_at,expires_at FROM payment_orders"
        )
    paid_renewal.process_pending(clock=lambda: now)
    assert _select("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'")[0] == "operator_review"
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert panel.writes == panel.resets == 0


def test_explicit_node_pending_cannot_be_reconciled_from_master_renewal(panel, monkeypatch):
    expected, now = _approve()
    original = panel.request
    async def pending(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST" and "/clients/update/" in url:
            return panel._response({"nodePending": True, "nodeResults":[{"nodeId":7,"status":"pending"}]})
        return response
    monkeypatch.setattr(panel, "request", pending)
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert json.loads(_select("SELECT evidence_json FROM panel_operations")[0])["node_apply_unverified"] is True
    assert panel.client["expiryTime"] == expected["expires_at"] * 1000
    reads = panel.reads
    paid_renewal.process_pending(clock=lambda: now + 31)
    assert panel.reads >= reads  # SVC-53 read-only probe; no remutation below
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert panel.writes == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 0


@pytest.mark.parametrize("operation", ["renew", "addon"])
def test_paid_service_with_split_client_and_traffic_response(panel, operation):
    panel.separate_traffic = True
    _, now = _approve() if operation == "renew" else _approve_addon("gib", 2)
    paid_renewal.process_pending(clock=lambda: now)
    paid_renewal.process_pending(clock=lambda: now + 1)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == 1
    assert panel.resets == (1 if operation == "renew" else 0)
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 1


@pytest.mark.parametrize("zero", [True, False])
def test_renewal_keeps_conflicting_readbacks_unknown_then_recovers_same_dispatch(panel, zero):
    panel.separate_traffic = True
    panel.disagree_after_update = True
    panel.client["traffic"] = {"up": 0 if zero else 5, "down": 0}
    target, now = _approve()
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert (panel.writes, panel.resets) == (1, 0 if zero else 1)
    trace = json.loads(_select("SELECT expected_effect_json FROM panel_operations")[0])["lifecycle"]
    facts = trace["stages"]
    assert facts["before"]["same_inbounds"]
    assert facts["update_ack"]["accepted"]
    assert facts["adapter_readback"]["expires_at"] == target["expires_at"]
    assert facts["worker_readback"]["expires_at"] != target["expires_at"]
    assert ("after_reset" in facts) is not zero
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0] == 0
    paid_renewal.process_pending(clock=lambda: now + 31)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert panel.writes == 1
    panel.delay_released = True
    if not zero:
        # Activity can legitimately exceed the pre-reset counter after the reset.
        panel.client["traffic"] = {"up": 7, "down": 0}
    paid_renewal.process_pending(clock=lambda: now + 1000)
    paid_renewal.process_pending(clock=lambda: now + 1001)
    assert _state() == ("complete", "completed", "succeeded")
    assert (panel.writes, panel.resets) == (1, 0 if zero else 1)
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 1


def test_addon_keeps_conflicting_readbacks_unknown_without_redispatch(panel):
    panel.separate_traffic = True
    panel.disagree_after_update = True
    _, now = _approve_addon("gib", 2)
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert panel.writes == 1 and panel.resets == 0
    trace = json.loads(_select("SELECT expected_effect_json FROM panel_operations")[0])["lifecycle"]
    assert trace["stages"]["update_ack"]["accepted"]
    assert trace["stages"]["adapter_readback"]["quota_bytes"] != trace["stages"]["worker_readback"]["quota_bytes"]
    panel.delay_released = True
    paid_renewal.process_pending(clock=lambda: now + 31)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == 1


@pytest.mark.parametrize("version", ["3.13.0", "3.13.5"])
def test_paid_partial_renewal_reduces_quota_without_replacing_unrelated_fields(panel, version):
    panel.version = "v" + version
    panel.renewal_payloads = []
    panel.client.update(totalGB=11 * 1024**3, traffic={"up": 0, "down": 0},
                        comment="keep fixture", reverse={"tag": "synthetic"}, inboundIds=[9, 11])
    with database.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET gb=10 WHERE plan_code='20gb_30d'")
    before = dict(panel.client)
    target, now = _approve()
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.renewal_payloads == [{"totalGB": 10 * 1024**3, "expiryTime": target["expires_at"] * 1000}]
    assert panel.resets == 0
    for key in ("comment", "reverse", "id", "subId", "inboundIds"):
        assert panel.client[key] == before[key]
    journal = json.loads(_select("SELECT expected_effect_json FROM panel_operations")[0])["lifecycle"]
    assert journal["stages"]["update_ack"]["ack_kind"] == "accepted"
    assert journal["stages"]["update_ack"]["update_contract"] == "partial_" + version.replace(".", "_")


@pytest.mark.parametrize("addon", [False, True])
def test_operator_readback_restarts_the_job_without_redispatch(panel, addon):
    from reconciliation_service import ReconciliationError, decision_binding, operator_decide

    panel.disagree_after_update = True
    panel.client["traffic"] = {"up": 0, "down": 0}
    _, now = _approve_addon("gib", 2) if addon else _approve()
    paid_renewal.process_pending(clock=lambda: now)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    with database.get_db() as conn:
        row = conn.execute("SELECT * FROM panel_operations").fetchone()
        evidence = json.loads(row["evidence_json"])
        evidence.setdefault("unknown_recovery", {})["escalated_at"] = now
        conn.execute("UPDATE panel_operations SET evidence_json=?", (json.dumps(evidence),))
        conn.execute("UPDATE scheduled_jobs SET state='operator_review' WHERE kind='fulfill_order'")
    scope = dict(operation_id=row["operation_id"], actor_id=ROOT, bot_id=BOT,
                 chat_id=ROOT, chat_type="private", decision="requeue", now=now + 3)
    with database.get_db() as conn:
        stamp = decision_binding(conn, **scope)
        with pytest.raises((PermissionError, ReconciliationError)):
            operator_decide(conn, **{**scope, "bot_id": OTHER_BOT}, **stamp, reason="fixture case reference")
        with pytest.raises(ReconciliationError):
            operator_decide(conn, **scope, binding=stamp["binding"],
                            generation=stamp["generation"] + 1, reason="fixture case reference")
        assert conn.execute("SELECT state FROM scheduled_jobs WHERE kind='fulfill_order'").fetchone()[0] == "operator_review"
        assert operator_decide(conn, **scope, **stamp, reason="fixture case reference")["requeued"]
        with pytest.raises(ReconciliationError):
            operator_decide(conn, **scope, **stamp, reason="fixture case reference")
    assert _state() == ("pending", "accepted", "needs_reconciliation")
    paid_renewal.process_pending(clock=lambda: now + 3)
    assert _state() == ("running", "accepted", "needs_reconciliation")
    assert panel.writes == 1
    panel.delay_released = True
    paid_renewal.process_pending(clock=lambda: now + 120)
    assert _state() == ("complete", "completed", "succeeded")
    assert panel.writes == 1
    assert _select("SELECT generation FROM panel_operations")[0] == stamp["generation"]
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE event_key LIKE '%:succeeded'")[0] == 1


def test_unreviewed_release_blocks_renewal_before_reset_and_never_resends(panel):
    _, now = _approve()
    panel.version = "3.13.6"
    paid_renewal.process_pending(clock=lambda: now)
    panel.version = "3.13.5"
    paid_renewal.process_pending(clock=lambda: now + 90)
    assert _state() == ("complete", "closed_refunded", "definite_failure")
    assert panel.writes == panel.resets == 0
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1
    assert json.loads(_select("SELECT evidence_json FROM panel_operations")[0])["proof"] == "unsupported_panel_version"
