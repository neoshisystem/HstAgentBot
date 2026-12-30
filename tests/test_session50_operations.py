"""Root adjustments and crash recovery with synthetic panel I/O."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

import database
import rep_bot
import reservation_dispatch
import reservation_service
import scheduler_service
from operation_worker import claim_prepared
from panel_adapters.base import LookupResult
from renewal_calculator import calculate_renewal
from test_callback_confirmations import BOT, ROOT, _button, _press, _select, db
from test_paid_renewal_worker import panel
from test_panel_state_fences import client, reserve

NOW = 1_800_000_000


def test_root_quota_form_routes(panel):
    picker = _press("v52:traffic:303", actor=ROOT, role="super_admin")
    choice = _button(picker, "v52:traffic:303:set_quota_bytes")
    form = _press(choice, actor=ROOT, role="super_admin")
    assert "KiB" in form.text


def crash_fixture(monkeypatch):
    rid = reserve()
    binding = database.get_account_panel_binding(account_id=303)
    before = replace(client(observed=NOW, used=20 * 1024**3), ref=(303, 9, binding["email"]))
    target = calculate_renewal(before, {"quota_bytes": 25 * 1024**3, "days": 30}, "reset_volume_time", NOW)
    with database.get_db() as conn:
        ticket = reservation_service.prepare_activation(conn, 303, rid, now=NOW)
        operation = reservation_dispatch.prepare(conn, ticket, binding, target, now=NOW)
        claim = claim_prepared(conn, operation_id=operation, now=NOW, lease_seconds=120)
        # Simulate the durable start marker written just before the panel effect.
        conn.execute("UPDATE operation_attempts SET evidence_json=? WHERE operation_id=?",
                     ('{"dispatch_started":true}', operation))
    observed = replace(before, quota_bytes=target["quota_bytes"], expires_at=target["expires_at"],
                       used_bytes=target["used_bytes"], enabled=True)
    monkeypatch.setattr(rep_bot, "send_admin_log", lambda *a, **kw: None)
    monkeypatch.setattr(scheduler_service, "due_expiry_warnings", lambda *a, **kw: [])
    return rid, operation, claim, observed


def sweep(now):
    return asyncio.run(rep_bot._watchdog_cycle(SimpleNamespace(bot=SimpleNamespace(id=BOT)), now=now))


def test_watchdog_recovers_after_panel_effect(panel, monkeypatch):
    rid, operation, claim, observed = crash_fixture(monkeypatch)
    calls = []

    class ReadOnly:
        async def get_client(self, identifier):
            calls.append(identifier)
            return LookupResult("found", observed)

        async def renew_client(self, *args):
            pytest.fail("recovery must not dispatch a mutation")

    monkeypatch.setattr(database, "get_panel_adapter_for_account", lambda _: ReadOnly())
    sweep(NOW + 121)
    assert _select("SELECT state FROM panel_operations WHERE operation_id=?", (operation,))[0] == "succeeded"
    assert database.get_reservation_by_id(rid)["status"] == "activated"
    assert len(calls) == 1


def root_press(callback, **kwargs):
    return _press(callback, role="super_admin", **{"actor": ROOT, **kwargs})


def enter_text(value):
    pages = []

    async def reply(text, **kwargs):
        pages.append(SimpleNamespace(text=text, markup=kwargs["reply_markup"]))

    update = SimpleNamespace(message=SimpleNamespace(text=value, reply_text=reply),
                             effective_user=SimpleNamespace(id=ROOT),
                             effective_chat=SimpleNamespace(id=ROOT, type="private"))
    context = SimpleNamespace(bot=SimpleNamespace(id=BOT), user_data={}, bot_data={})
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, context))
    return pages[-1]


@pytest.mark.parametrize("route,value,field,expected", [
    ("traffic:set_quota_bytes", "513 B", "totalGB", 513),
    ("traffic:set_quota_bytes", "۱٫۵ KiB", "totalGB", 1536),
    ("traffic:set_quota_bytes", "2 MiB", "totalGB", 2 * 1024**2),
    ("traffic:set_quota_bytes", "3 GiB", "totalGB", 3 * 1024**3),
    ("traffic:unlimited_quota", None, "totalGB", 0),
    ("expiry:unlimited_time", None, "expiryTime", 0),
    ("expiry:set_expiry_utc", "2030-01-02 12:00", "expiryTime", 1893573000000),
    ("expiry:set_remaining_days", "۲", "expiryTime", (NOW + 2 * 86400) * 1000),
])
def test_root_callback_fsm_panel_audit(panel, monkeypatch, route, value, field, expected):
    import root_account_adjustment as adjustment
    from crypto_store import decrypt_secret

    clock = [NOW]
    monkeypatch.setattr(rep_bot.time, "time", lambda: clock[0])
    family, mode = route.split(":")
    preview = root_press(f"v52:{family}:303:{mode}")
    if value is not None:
        preview = enter_text(value)
    assert "پیش از تغییر" in preview.text and "پس از تغییر" in preview.text
    yes = _button(preview, "v52:ok:")
    assert panel.writes == 0
    clock[0] += 45
    root_press(yes)
    assert panel.writes == 1 and panel.client[field] == expected
    operation = _select("SELECT * FROM panel_operations WHERE kind=?", (adjustment.KIND,))
    request = decrypt_secret(operation["request_cipher"], adjustment.DOMAIN)
    assert operation["state"] == "succeeded" and operation["request_cipher"] != request
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action=?", (adjustment.KIND,))[0] == 1
    root_press(yes)
    assert panel.writes == 1


def test_invalid_form_can_be_corrected_without_operation(panel):
    root_press("v52:traffic:303:set_quota_bytes")
    assert "حجم مثبت" in enter_text("0 GiB").text
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert _select("SELECT COUNT(*) FROM action_confirmations WHERE action='account.adjust'")[0] == 0
    assert _button(enter_text("2 KiB"), "v52:ok:")


@pytest.mark.parametrize("changed", ["actor", "chat", "bot", "account", "panel", "expiry", "blocked"])
def test_root_confirmation_is_bound(panel, monkeypatch, changed):
    from test_callback_confirmations import OTHER_BOT, OWNER

    clock = [NOW]
    monkeypatch.setattr(rep_bot.time, "time", lambda: clock[0])
    yes = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:")
    options = {}
    with database.get_db() as conn:
        if changed == "actor":
            options["actor"] = OWNER
        elif changed == "chat":
            options["chat_type"] = "group"
        elif changed == "bot":
            options["bot"] = OTHER_BOT
        elif changed == "account":
            conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
        elif changed == "panel":
            conn.execute("UPDATE panels SET revision=revision+1 WHERE id=9")
        elif changed == "blocked":
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (ROOT,))
        else:
            clock[0] += 301
    root_press(yes, **options)
    assert not panel.writes and _select("SELECT COUNT(*) FROM panel_operations")[0] == 0


def test_root_audit_failure_retries_local_only(panel, monkeypatch):
    from root_account_adjustment import KIND

    yes = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:")
    with database.get_db() as conn:
        conn.execute(f"""CREATE TRIGGER refuse_audit BEFORE INSERT ON audit_logs WHEN new.action='{KIND}'
                         BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END""")
    root_press(yes)
    assert panel.writes == 1
    assert _select("SELECT state,lease_until FROM panel_operations")[:] == ("dispatching", None)
    assert _select("SELECT COUNT(*) FROM operation_locks")[0] == 1
    reads = panel.reads
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER refuse_audit")
    root_press(yes)
    assert panel.writes == 1 and panel.reads == reads
    assert _select("SELECT state FROM panel_operations")[0] == "succeeded"
    assert _select("SELECT COUNT(*) FROM operation_locks")[0] == 0
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action=?", (KIND,))[0] == 1


def test_root_rechecks_current_permission_after_adapter_preread(panel):
    yes = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:")

    def block(_):
        with database.get_db() as conn:
            conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?", (ROOT,))

    panel.on_get = block
    root_press(yes)
    assert panel.writes == 0
    assert _select("SELECT state FROM panel_operations")[0] == "definite_failure"


def test_root_mismatching_readback_keeps_lock(panel, monkeypatch):
    yes = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:")
    request = panel.request

    async def mismatching(method, url, **kwargs):
        response = await request(method, url, **kwargs)
        if method == "POST":
            panel.client["expiryTime"] = 2_000_000_000_000
        return response

    monkeypatch.setattr(panel, "request", mismatching)
    root_press(yes)
    root_press(yes)
    assert panel.writes == 1
    assert _select("SELECT state FROM panel_operations")[0] == "needs_reconciliation"
    assert _select("SELECT COUNT(*) FROM operation_locks")[0] == 1


def test_reset_preview_warns_about_reenable(panel):
    panel.client["enable"] = False
    panel.client["traffic"] = {"up": panel.client["totalGB"], "down": 0}
    page = root_press("v52:traffic:303:reset_usage")
    assert "دوباره فعال" in page.text and _button(page, "v52:ok:")


@pytest.mark.parametrize("case", ["active_lease", "legacy_binding", "attempt_missing", "timeout",
                                  "identity", "quota", "expiry", "used", "generation", "replaced_lock", "audit"])
def test_recovery_holds_guard_on_ambiguous_or_failed_finalization(panel, monkeypatch, case):
    rid, operation, claim, observed = crash_fixture(monkeypatch)
    calls = []
    before = _select("SELECT COUNT(*) FROM financial_ledger")[0]
    with database.get_db() as conn:
        if case == "replaced_lock":
            conn.execute("UPDATE operation_locks SET token='replacement' WHERE lock_key='account:303'")
        elif case == "legacy_binding":
            conn.execute("UPDATE panel_operations SET request_cipher='legacy' WHERE operation_id=?", (operation,))
        elif case == "attempt_missing":
            conn.execute("DELETE FROM operation_attempts")
        elif case == "audit":
            conn.execute("""CREATE TRIGGER refuse_audit BEFORE INSERT ON audit_logs
                            WHEN new.action='activate_reservation'
                            BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END""")

    class ReadOnly:
        async def get_client(self, identifier):
            calls.append(identifier)
            if case == "timeout":
                raise TimeoutError
            if case == "generation":
                with database.get_db() as conn:
                    conn.execute("UPDATE panel_operations SET generation=generation+1")
            changes = {"identity": {"ref": (304, 9, identifier)}, "quota": {"quota_bytes": 1},
                       "expiry": {"expires_at": 2_000_000_000}, "used": {"used_bytes": 1}}
            return LookupResult("found", replace(observed, **changes.get(case, {})))

    monkeypatch.setattr(database, "get_panel_adapter_for_account", lambda _: ReadOnly())
    sweep(NOW + (30 if case == "active_lease" else 121))
    assert database.get_reservation_by_id(rid)["status"] == "pending"
    assert _select("SELECT state FROM panel_operations")[0] == (
        "dispatching" if case == "active_lease" else "needs_reconciliation")
    assert _select("SELECT COUNT(*) FROM operation_locks")[0] == 2
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == before
    if case in {"active_lease", "replaced_lock", "legacy_binding", "attempt_missing"}:
        assert not calls
    if case == "audit":
        with database.get_db() as conn:
            conn.execute("DROP TRIGGER refuse_audit")
        sweep(NOW + 122)
        sweep(NOW + 123)
        assert database.get_reservation_by_id(rid)["status"] == "activated"
        assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='activate_reservation'")[0] == 1


def test_two_recovery_readers_finalize_once(panel, monkeypatch):
    rid, operation, claim, observed = crash_fixture(monkeypatch)
    reads = []
    ready = asyncio.Event()

    class Reader:
        async def get_client(self, identifier):
            reads.append(identifier)
            if len(reads) == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=3)
            return LookupResult("found", observed)

    monkeypatch.setattr(database, "get_panel_adapter_for_account", lambda _: Reader())

    async def race():
        return await asyncio.gather(*(reservation_dispatch.recover(operation, now=NOW + 121)
                                      for _ in range(2)), return_exceptions=True)

    results = asyncio.run(race())
    assert results.count(True) == 1 and len(reads) == 2
    assert database.get_reservation_by_id(rid)["status"] == "activated"
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='activate_reservation'")[0] == 1
    sweep(NOW + 122)
    assert len(reads) == 2


def test_watchdog_real_dispatch_cut_after_effect(panel, monkeypatch):
    from test_account_rotation_worker import ProcessInterrupted

    rid = reserve()
    before = _select("SELECT COUNT(*) FROM financial_ledger")[0]
    panel.client["enable"] = False
    panel.interrupt = True
    monkeypatch.setattr(rep_bot, "send_admin_log", lambda *args: None)
    monkeypatch.setattr(scheduler_service, "due_expiry_warnings", lambda *a, **kw: [])
    with pytest.raises(ProcessInterrupted):
        sweep(NOW)
    assert panel.writes == 1 and panel.resets == 1
    assert database.get_reservation_by_id(rid)["status"] == "pending"
    panel.interrupt = False
    sweep(NOW + 121)
    sweep(NOW + 122)
    assert database.get_reservation_by_id(rid)["status"] == "activated"
    assert panel.writes == 1 and panel.resets == 1
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == before
    assert _select("SELECT COUNT(*) FROM operation_locks")[0] == 0


def test_competing_root_confirmations_only_write_once(panel, monkeypatch):
    from root_account_adjustment import confirm
    from test_callback_confirmations import _button

    first = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:").split(":")[-1]
    second = _button(root_press("v52:traffic:303:unlimited_quota"), "v52:ok:").split(":")[-1]
    request = panel.request
    seen_write = asyncio.Event()
    paused = asyncio.Event()

    async def stall(method, url, **kwargs):
        if method == "POST":
            seen_write.set()
            await asyncio.wait_for(paused.wait(), timeout=3)
        return await request(method, url, **kwargs)

    monkeypatch.setattr(panel, "request", stall)
    ctx = {"actor_tg_id": ROOT, "bot_id": BOT, "chat_id": ROOT, "chat_type": "private"}

    async def race():
        task = asyncio.create_task(confirm(ctx, first))
        try:
            await asyncio.wait_for(seen_write.wait(), timeout=3)
            # A separate confirmation and a duplicate of the first both encounter
            # the same account guard while the original send is outstanding.
            with pytest.raises(ValueError, match="قفل"):
                await confirm(ctx, second)
            assert await confirm(ctx, first) == "dispatching"
            rid = reserve()
            with database.get_db() as conn:
                assert reservation_service.prepare_activation(conn, 303, rid) is None
        finally:
            paused.set()
        return await task

    assert asyncio.run(race()) == "succeeded" and panel.writes == 1


def test_root_cannot_dispatch_while_reservation_holds_account(panel):
    rid = reserve()
    with database.get_db() as conn:
        assert reservation_service.prepare_activation(conn, 303, rid) is not None
    yes = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:")
    root_press(yes)
    assert panel.writes == 0
    assert _select("SELECT COUNT(*) FROM panel_operations")[0] == 0
    assert _select("SELECT COUNT(*) FROM operation_locks")[0] == 2


def test_root_and_legacy_renewal_share_account_guard(panel, monkeypatch):
    code = _select("SELECT account_code FROM accounts WHERE id=303")[0].lower()
    key = f"account-renewal:{code}"
    legacy_token = database.acquire_operation_lock(key, ttl_seconds=None)
    yes = _button(root_press("v52:expiry:303:unlimited_time"), "v52:ok:")
    root_press(yes)
    assert panel.writes == 0
    assert database.release_operation_lock(key, legacy_token)

    request = panel.request

    async def observe_lock(method, url, **kwargs):
        if method == "POST":
            assert database.acquire_operation_lock(key, ttl_seconds=None) is None
        return await request(method, url, **kwargs)

    monkeypatch.setattr(panel, "request", observe_lock)
    root_press(yes)
    assert panel.writes == 1 and _select("SELECT state FROM panel_operations")[0] == "succeeded"


def test_explicit_node_pending_reservation_retains_both_locks(panel, monkeypatch):
    rid=reserve()
    before = _select("SELECT COUNT(*) FROM financial_ledger")[0]
    panel.client["enable"]=False
    original=panel.request
    async def pending(method,url,**kwargs):
        response=await original(method,url,**kwargs)
        if method=="POST" and "/clients/update/" in url:
            return panel._response({"nodePending":True,"nodeResults":[{"nodeId":7,"status":"pending"}]})
        return response
    monkeypatch.setattr(panel,"request",pending)
    monkeypatch.setattr(rep_bot,"send_admin_log",lambda *a:None)
    monkeypatch.setattr(scheduler_service,"due_expiry_warnings",lambda *a,**kw:[])
    sweep(NOW)
    assert database.get_reservation_by_id(rid)["status"]=="pending"
    assert _select("SELECT state FROM panel_operations")[0]=="needs_reconciliation"
    assert json.loads(_select("SELECT evidence_json FROM panel_operations")[0])["node_apply_unverified"] is True
    sweep(NOW+121)
    assert database.get_reservation_by_id(rid)["status"]=="pending"
    assert _select("SELECT COUNT(*) FROM operation_locks")[0]==2
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0]==before
    assert panel.writes==1


def test_explicit_node_pending_root_adjustment_keeps_lock(panel,monkeypatch):
    yes=_button(root_press("v52:expiry:303:unlimited_time"),"v52:ok:")
    original=panel.request
    async def pending(method,url,**kwargs):
        response=await original(method,url,**kwargs)
        if method=="POST":
            return panel._response({"nodePending":True})
        return response
    monkeypatch.setattr(panel,"request",pending)
    root_press(yes)
    root_press(yes)
    assert panel.writes==1
    assert _select("SELECT state FROM panel_operations")[0]=="needs_reconciliation"
    assert json.loads(_select("SELECT evidence_json FROM panel_operations")[0])["node_apply_unverified"] is True
    assert _select("SELECT COUNT(*) FROM operation_locks")[0]==1


def test_service_connection_private_preview_and_cancel(panel):
    panel.client["inboundIds"] = [7]
    card = _press("v52:account:303")
    card = _press(_button(card, "v52:account:access:"))
    pause = _button(card, "v52:traffic:303:pause")
    assert not any(b.callback_data == "v52:traffic:303:suspend"
                   for row in card.markup.inline_keyboard for b in row)
    preview = _press(pause)
    assert "قطع موقت" in preview.text
    cancelled = _press(_button(preview, "v52:no:"))
    assert _button(cancelled, "v52:account:303")
    assert not _select("SELECT COUNT(*) FROM panel_operations")[0]
    admin = root_press("v52:account:303")
    admin = root_press(_button(admin, "v52:account:access:"))
    prompt = root_press(_button(admin, "v52:traffic:303:suspend"))
    assert "دلیل" in prompt.text
    proposed = enter_text("بررسی درخواست مالک")
    assert "تعلیق مدیریتی" in proposed.text
    assert _button(root_press(_button(proposed, "v52:no:")), "v52:account:303")
    assert panel.writes == 0


def test_connection_modes_recheck_direct_rep_and_bot(panel):
    from root_account_adjustment import connection_modes
    with database.get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO bot_users(telegram_id,role) VALUES(303,'rep')")
        conn.execute("UPDATE accounts SET rep_id=202 WHERE id=303")
        ctx = dict(actor_tg_id=303, chat_id=303, chat_type="private", bot_id=BOT, persona="rep")
        assert connection_modes(conn, ctx, 303) == ("pause", "suspend")
        assert not connection_modes(conn, dict(ctx, chat_type="group"), 303)
        assert not connection_modes(conn, dict(ctx, actor_tg_id=102, chat_id=102), 303)
        assert not connection_modes(conn, dict(ctx, persona="user"), 303)
        conn.execute("UPDATE representatives SET is_active=0 WHERE id=202")
        assert not connection_modes(conn, ctx, 303)
    assert panel.writes == 0


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("version", ["3.13.0", "3.13.5"])
def test_pause_layer_and_ambiguous_write(panel, monkeypatch, unknown, version):
    panel.version = version
    panel.client["inboundIds"] = [7, 9]
    immutable = {k: v for k, v in panel.client.items() if k != "enable"}
    writes = []
    original = panel.request

    async def send(method, url, **kwargs):
        if method == "POST" and url.endswith(("/bulkDisable", "/bulkEnable")):
            assert kwargs["json"] == {"emails": [panel.client["email"]]}
            writes.append(url.split("/")[-1])
            panel.client["enable"] = url.endswith("/bulkEnable")
            if unknown:
                raise TimeoutError("synthetic")
            return panel._response({"changed": 1, "nodeResults": [
                {"nodeId": 9, "status": "applied", "reason": "private-node-message"}]})
        return await original(method, url, **kwargs)
    monkeypatch.setattr(panel, "request", send)

    def preview(mode, press=_press):
        card = press("v52:account:303")
        controls = press(_button(card, "v52:account:access:"))
        form = press(_button(controls, "v52:traffic:303:" + mode))
        if mode in ("suspend", "lift"):
            form = enter_text("بررسی وضعیت اتصال")
        return _button(form, "v52:ok:")

    pause = preview("pause")
    decision = _press(pause)
    _press(pause)
    assert writes == ["bulkDisable"], decision.text
    journal = _select("SELECT evidence_json FROM operation_attempts")[0]
    receipt = json.loads(journal)
    assert "private-node-message" not in journal
    assert receipt["ack"] == ("transport_error" if unknown else "accepted")
    if not unknown:
        assert receipt["contract"] == "partial_" + version.replace(".", "_")
        assert receipt["node_results"] == [{"node_id": 9, "status": "applied"}]
    if unknown:
        assert _select("SELECT state FROM panel_operations")[0] == "needs_reconciliation"
        assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    else:
        stale = preview("resume")
        root_press(preview("suspend", root_press))
        _press(stale)
        card = _press("v52:account:303")
        assert "تعلیق مدیریتی" in card.text
        assert _button(card, "v52:support:") and not any((b.callback_data or "").startswith(
            ("v52:account:access:", "v52:renew:", "v52:addon:")) for row in card.markup.inline_keyboard for b in row)
        card = _press("v52:account:access:303")
        assert not any((b.callback_data or "").startswith(("v52:renew:", "v52:addon:", "v52:rotate:", "v52:traffic:"))
                       for row in card.markup.inline_keyboard for b in row)
        root_press(preview("lift", root_press))
        _press(stale)
        assert writes == ["bulkDisable"] and not panel.client["enable"]
        _press(preview("resume"))
        assert writes == ["bulkDisable", "bulkEnable"] and panel.client["enable"]
        root_press(preview("suspend", root_press))
        assert not panel.client["enable"]
        root_press(preview("lift", root_press))
        assert panel.client["enable"] and len(writes) == 4
    assert {k: v for k, v in panel.client.items() if k != "enable"} == immutable
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0


def test_unreviewed_panel_cannot_toggle_even_after_preview(panel):
    form = _press("v52:traffic:303:pause")
    yes = _button(form, "v52:ok:")
    panel.version = "3.13.6"
    assert "نسخه" in _press(yes).text
    assert panel.client["enable"] and not panel.writes
    evidence = json.loads(_select("SELECT evidence_json FROM operation_attempts")[0])
    assert evidence["reason"] == "unsupported_panel_version" and evidence["not_applied_proven"]
    assert _select("SELECT state FROM panel_operations")[0] == "definite_failure"
