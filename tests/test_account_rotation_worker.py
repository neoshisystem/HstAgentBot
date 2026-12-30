"""Offline Telegram-to-panel rotation acceptance using the real 3X-UI adapter."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

import database
import rotation_service
from crypto_store import decrypt_secret, encrypt_secret
from test_callback_confirmations import _press, _button, _select, db
from test_v52_xui_sub import wire


class ProcessInterrupted(BaseException):
    """Simulate a process disappearing before dispatch can record its result."""


class Panel:
    version = "3.13.0"

    def __init__(self):
        self.client = wire("original-link")
        self.client["email"] = "v52-account-303@example.invalid"
        self.client["id"] = "05faf54d-7c09-4904-aad9-c5cfe5ee9ebc"
        self.inbound_uuid = self.client["id"]
        self.protocol = "vless"
        self.writes = 0
        self.reads = 0
        self.interrupt = False
        self.on_get = None

    async def request(self, method, url, **kwargs):
        if method == "GET" and url.endswith("/server/status"):
            return self._response({"panelVersion": self.version})
        if method == "POST" and "/clients/update/" in url:
            self.writes += 1
            payload = kwargs["json"]
            self.client.update(payload)
            self.inbound_uuid = self.client["id"]
            if self.interrupt:
                raise ProcessInterrupted
            return self._response(None)
        if method == "GET" and url.endswith("/inbounds/list"):
            return self._response([{
                "id": 9, "protocol": self.protocol,
                "settings": {"clients": [{"email": self.client["email"], "id": self.inbound_uuid}]},
            }])
        if method == "GET" and "/clients/get/" in url:
            self.reads += 1
            if self.on_get:
                self.on_get(self.reads)
            return self._response(deepcopy(self.client))
        raise AssertionError((method, url))

    @staticmethod
    def _response(obj):
        return SimpleNamespace(status_code=200, json=lambda: {"success": True, "obj": obj})


@pytest.fixture
def panel(db, monkeypatch):
    transport = Panel()
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO panels(id,panel_code,name,panel_type,raw_url,auth_cipher) "
            "VALUES(9,'fixture','Fixture','3x-ui','https://p.example.invalid/panel/api-docs',?)",
            (encrypt_secret("synthetic-panel-bearer", "hstagent/columns/v1"),),
        )
        conn.execute("UPDATE accounts SET panel_id=9,sub_id=NULL,sub_id_cipher=? WHERE id=303",
                     (encrypt_secret(transport.client["subId"], "hstagent/columns/v1"),))
    monkeypatch.setattr("requests.Session", lambda: transport)
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: True)
    return transport


def _preview(kind):
    next_step = _button(_press(f"v52:rotate:{kind}:303"), "v52:rotate:confirm:")
    return _button(_press(next_step), "v52:ok:")


def _queue(kind):
    callback = _preview(kind)
    assert "در صف" in _press(callback).text
    return callback


def _operation():
    return _select("SELECT * FROM panel_operations")


@pytest.mark.parametrize("kind", ["sub", "cred"])
def test_rotation_confirms_persists_and_finalizes_once(panel, kind):
    old_sub, old_uuid = panel.client["subId"], panel.client["id"]
    callback = _queue(kind)
    assert "در صف" in _press(callback).text
    row = _operation()
    assert row["state"] == "prepared" and row["order_id"] is None
    assert panel.writes == panel.reads == 0
    request = json.loads(decrypt_secret(row["request_cipher"], "hstagent/columns/v1"))["request"]
    candidate = request["candidate"] if kind == "sub" else request["candidate"]["id"]
    assert candidate not in row["request_cipher"] + row["expected_effect_json"]
    rotation_service.process_pending()
    result = _press(callback).text
    assert "بازخوانی پنل تأیید شد" in result
    if kind == "cred":
        assert "وضعیت قطع نشست‌های قبلی" in result
    assert candidate not in result
    assert _operation()["state"] == "succeeded"
    rotation_service.process_pending()
    assert panel.writes == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 1
    assert _select("SELECT revision FROM accounts WHERE id=303")[0] == 2
    if kind == "sub":
        assert database.read_account_sub_id(303) == candidate
        assert panel.client["id"] == old_uuid
    else:
        assert panel.inbound_uuid == panel.client["id"] == candidate
        assert database.read_account_sub_id(303) == panel.client["subId"] == old_sub


@pytest.mark.parametrize("kind", ["sub", "cred"])
def test_recovery_reads_after_crash_and_never_replays_mutation(panel, kind):
    callback = _queue(kind)
    panel.interrupt = True
    now = [200]
    with pytest.raises(ProcessInterrupted):
        rotation_service.process_pending(clock=lambda: now[0])
    assert _operation()["state"] == "dispatching" and panel.writes == 1
    now[0] = 320
    rotation_service.process_pending(clock=lambda: now[0])
    assert "نتیجه هنوز قطعی نیست" in _press(callback).text
    assert _operation()["state"] == "needs_reconciliation"
    now[0] = 351
    if kind == "cred":
        # A matching central UUID alone is insufficient if one inbound still differs.
        correct = panel.inbound_uuid
        panel.inbound_uuid = "stale-inbound-value"
        rotation_service.process_pending(clock=lambda: now[0])
        assert _operation()["state"] == "needs_reconciliation"
        panel.inbound_uuid = correct
        now[0] += 31
    rotation_service.process_pending(clock=lambda: now[0])
    assert _operation()["state"] == "succeeded"
    assert panel.writes == 1
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1


def test_recorded_result_survives_failed_finalize(panel, monkeypatch):
    _queue("sub")
    def stop_before_finalize(*args, **kwargs):
        raise ProcessInterrupted
    with monkeypatch.context() as scope:
        scope.setattr(rotation_service, "finalize_success", stop_before_finalize)
        with pytest.raises(ProcessInterrupted):
            rotation_service.process_pending()
    row = _operation()
    assert row["state"] == "dispatching" and row["lease_until"] is None
    assert _select("SELECT outcome FROM operation_attempts")[0] == "success"
    assert database.read_account_sub_id(303) == "original-link"
    before = (panel.reads, panel.writes)
    rotation_service.process_pending()
    assert _operation()["state"] == "succeeded"
    assert (panel.reads, panel.writes) == before


def test_revoked_authority_before_send_leaves_no_remote_effect(panel):
    _queue("sub")
    def revoke_on_second_read(count):
        if count == 2:
            with database.get_db() as conn:
                conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=101")
    panel.on_get = revoke_on_second_read
    rotation_service.process_pending()
    assert panel.writes == 0
    assert _operation()["state"] == "definite_failure"
    assert database.read_account_sub_id(303) == "original-link"


def test_unsupported_credential_scope_fails_before_write(panel):
    panel.protocol = "trojan"
    _queue("cred")
    rotation_service.process_pending()
    assert panel.writes == 0
    assert _operation()["state"] == "definite_failure"


def test_changed_preview_revision_leaves_nonce_unused(panel):
    callback = _preview("sub")
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET revision=revision+1 WHERE id=303")
    assert "تأیید انجام نشد" in _press(callback).text
    assert _operation() is None
    assert _select("SELECT consumed_at FROM action_confirmations WHERE nonce=?", (callback[7:],))[0] is None


def test_explicit_node_pending_rotation_does_not_finalize_master_only(panel, monkeypatch):
    import time
    now=int(time.time())
    old=panel.client["subId"]
    callback=_queue("sub")
    original=panel.request
    async def pending(method,url,**kwargs):
        response=await original(method,url,**kwargs)
        if method=="POST" and "/clients/update/" in url:
            return panel._response({"nodePending":True,"nodeResults":[{"nodeId":7,"status":"pending","reason":"private-node-message"}]})
        return response
    monkeypatch.setattr(panel,"request",pending)
    rotation_service.process_pending(clock=lambda:now)
    assert panel.client["subId"]!=old
    assert _operation()["state"]=="needs_reconciliation"
    assert json.loads(_operation()["evidence_json"])["node_apply_unverified"] is True
    journal = _select("SELECT evidence_json FROM operation_attempts")[0]
    assert "private-node-message" not in journal
    assert json.loads(journal)["node_results"] == [{"node_id": 7, "status": "pending"}]
    reads=panel.reads
    rotation_service.process_pending(clock=lambda:now+31)
    assert _operation()["state"]=="needs_reconciliation"
    assert panel.reads>=reads and panel.writes==1  # SVC-53 read-only probe
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0]==0


def test_first_promotion_keeps_unsent_personal_intent_but_not_repair(panel):
    import rep_tree_service as tree
    _queue("sub")
    with database.get_db() as conn:
        owner=conn.execute("SELECT owner_tg_id FROM accounts WHERE id=303").fetchone()[0]
        root={"actor_tg_id":777}
        before=tuple(conn.execute("SELECT * FROM panel_operations").fetchone())
        args=dict(rep_code="first", name="First", conn=conn)
        conn.execute("UPDATE panel_operations SET state='needs_reconciliation'")
        with pytest.raises(tree.ReparentBlocked):
            tree.promote_actor(root,owner,**args)
        conn.execute("UPDATE panel_operations SET state='prepared'")
        rep=tree.promote_actor(root,owner,**args)
        assert rep["created"] and rep["edge_created"]
        assert tuple(conn.execute("SELECT * FROM panel_operations").fetchone())==before
        assert conn.execute("SELECT rep_id FROM accounts WHERE id=303").fetchone()[0] != rep["rep_id"]
        conn.execute("UPDATE rep_edges SET active=0 WHERE id=?",(rep["edge_id"],))
        with pytest.raises(tree.ReparentBlocked):
            tree.link_rep_edge(conn,rep["rep_id"],None)
    assert panel.writes==panel.reads==0


@pytest.mark.parametrize("kind", ["cred","sub"])
def test_expiry_precedes_backoff_and_disabled_gate_without_dispatch(panel,monkeypatch,kind):
    _queue(kind)
    now=_operation()["created_at"]+rotation_service.unknown_policy().prepared_ttl_seconds+1
    with database.get_db() as conn:
        conn.execute("UPDATE panel_operations SET evidence_json=?",
                     (json.dumps({"unknown_recovery":{"next_attempt_at":now+1000}}),))
    monkeypatch.setattr(database,"v52_feature_available",lambda *a:False)
    for _ in range(2):
        assert rotation_service.process_pending(clock=lambda:now)
    assert _operation()["state"]=="definite_failure"
    evidence=json.loads(_select("SELECT evidence_json FROM operation_attempts")[0])
    assert evidence["dispatch_started"] is False and evidence["wire_write_started"] is False
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0]==1
    assert panel.writes==panel.reads==0


def test_private_direct_qr_after_link_change_requires_fresh_binding(panel,monkeypatch):
    import asyncio
    import rep_bot
    from unittest.mock import AsyncMock
    from test_callback_confirmations import BOT,OWNER
    import sub_manager
    monkeypatch.setattr(sub_manager,"_panel_subscription_base",lambda *_:"https://fixture.invalid/sub")
    callback=_queue("sub")
    rotation_service.process_pending()
    result=_press(callback)
    direct=_button(result,"v52:direct:")
    assert _button(result,"v52:cfg:")=="v52:cfg:303"
    msg=SimpleNamespace(message_id=11,reply_photo=AsyncMock(),chat=SimpleNamespace(id=OWNER,type="private"))
    query=SimpleNamespace(data=direct,message=msg,edit_message_text=AsyncMock(),answer=AsyncMock())
    factory = SimpleNamespace(resolve_account_adapter=lambda aid: database._get_panel_adapter(9))
    ctx=SimpleNamespace(user_data={},bot_data={"panel_adapter_factory":factory},bot=SimpleNamespace(id=BOT))
    update=SimpleNamespace(effective_user=SimpleNamespace(id=OWNER),effective_chat=msg.chat,
                           effective_message=msg,callback_query=query)
    def open_link():
        asyncio.run(rep_bot._dispatch_v52_callback(update,ctx,role="user"))
        if query.edit_message_text.await_args:
            return query.edit_message_text.await_args.args[0]
        return msg.reply_photo.await_args.kwargs["caption"]
    url="https://fixture.invalid/sub/"+panel.client["subId"]
    assert url in open_link()
    query.edit_message_text.assert_not_awaited()
    assert msg.reply_photo.await_args.kwargs["photo"].getvalue().startswith(b"\x89PNG")
    with monkeypatch.context() as patch:
        def fail_qr(*args):
            raise RuntimeError("offline renderer")
        patch.setattr("config_delivery_ui._qr_bytes", fail_qr)
        error = open_link()
        assert "QR تأیید نشد" in error and url not in error
        assert msg.reply_photo.await_count == 1
    panel.client["subId"]="changed-after-delivery"
    assert url not in open_link()
    assert msg.reply_photo.await_count==1 and panel.writes==1


def test_root_rotation_notifies_bound_owner_without_secrets(panel):
    from test_callback_confirmations import OWNER, ROOT
    from paid_renewal_delivery import _notice
    from gateway_service import _cache_key

    def press(data):
        return _press(data, actor=ROOT, role="super_admin")

    with database.get_db() as conn:
        conn.execute("INSERT INTO bot_users(telegram_id,role) VALUES(?,'end_user')", (ROOT,))
        old_key = _cache_key(conn.execute("SELECT * FROM accounts WHERE id=303").fetchone())
    import profile_360
    _, rows = profile_360._services_page(OWNER, "users", "1")
    callback, = [b.callback_data for buttons in rows for b in buttons
                 if b.callback_data.startswith("v52:p360acc:303:")]
    card = press(callback)
    assert _button(card, "p360:view:") == f"p360:view:{OWNER}:users:1"
    controls = press(_button(card, "v52:account:access:"))
    assert _button(controls, "v52:account:") == "v52:account:303"
    first = _button(press(_button(controls, "v52:rotate:sub:")), "v52:rotate:confirm:")
    ok = _button(press(first), "v52:ok:")
    assert "در صف" in press(ok).text
    rotation_service.process_pending()
    rotation_service.process_pending()
    assert panel.writes == 1 and _operation()["state"] == "succeeded"
    with database.get_db() as conn:
        assert old_key != _cache_key(conn.execute("SELECT * FROM accounts WHERE id=303").fetchone())
        owner_row, = conn.execute("SELECT * FROM delivery_outbox WHERE chat_id=?", (OWNER,)).fetchall()
        row = dict(owner_row)
        row["resource_id"] = decrypt_secret(row["resource_id"], "hstagent/columns/v1")
        notice = _notice(conn, row)
        assert notice["account_id"] == 303 and panel.client["subId"] not in str(notice)
        assert _notice(conn, dict(row, chat_id=102)) is None
        conn.execute("UPDATE accounts SET owner_tg_id=102 WHERE id=303")
        assert _notice(conn, row) is None


def test_gateway_cache_does_not_serve_previous_uuid_after_rotation(panel):
    import asyncio
    import gateway_service
    cache, calls = {}, []

    async def configs(email):
        calls.append(email)
        return [SimpleNamespace(uri="vless://" + panel.client["id"] + "@fixture.invalid")]
    factory = SimpleNamespace(resolve_account_adapter=lambda _: SimpleNamespace(get_client_configs=configs))

    def get_configs():
        row = _select("SELECT * FROM accounts WHERE id=303")
        with database.get_db() as conn:
            uris, failures = asyncio.run(gateway_service.collect_configs(
                [row], factory, conn=conn, cache=cache, cache_ttl=30, max_entries=4, timeout=2, concurrency=1))
        assert failures == 0 and len(uris) == 1
        return uris[0]

    old = get_configs()
    assert old == get_configs() and len(calls) == 1
    _queue("cred")
    rotation_service.process_pending()
    async def stale(email):
        return [SimpleNamespace(uri=old)]
    stale_factory = SimpleNamespace(resolve_account_adapter=lambda _: SimpleNamespace(get_client_configs=stale))
    with database.get_db() as conn:
        fresh = conn.execute("SELECT * FROM accounts WHERE id=303").fetchone()
        uris, failures = asyncio.run(gateway_service.collect_configs(
            [fresh], stale_factory, conn=conn, cache=cache, cache_ttl=30, max_entries=4, timeout=2, concurrency=1))
        assert not uris and failures == 1
    new = get_configs()
    assert new != old and panel.client["id"] in new
    assert panel.writes == 1 and len(calls) == 2

@pytest.mark.parametrize("kind,outcome,ack", [
    ("sub", "accepted", "accepted"), ("cred", "accepted", "accepted"),
    ("sub", "partial", "inbound_rejected"), ("sub", "comment", "accepted"),
    ("sub", "type_error", "invalid_json_type"),
    ("sub", "refused", "inbound_rejected"), ("sub", "timeout", "transport_error"),
    ("sub", "malformed", "bad_success_flag"), ("cred", "drift", "accepted"),
    ("sub", "drift", "accepted"), ("sub", "stale", "accepted"),
])
@pytest.mark.parametrize("version", ["3.13.0", "3.13.5"])
def test_native_record_rotation_wire_and_receipt(panel, monkeypatch, kind, outcome, ack, version):
    panel.version = version
    # ClientRecord.id is numeric, while the input field id carries the UUID.
    import time
    panel.client.update(subId="179ca592-d4aa-4448-9664-d973aa73f122",
                        flow="xtls-rprx-vision", clientHostRuleIds=[2], reverse=None,
                        allowedIPs="", inboundIds=[9, 11])
    with database.get_db() as conn:
        conn.execute("UPDATE accounts SET sub_id_cipher=? WHERE id=303",
                     (encrypt_secret(panel.client["subId"], "hstagent/columns/v1"),))
    old = deepcopy(panel.client)
    # ClientRecord.allowedIPs is a string; model.Client takes []string.
    # BuildClientPayloads projects one flow, not every inbound's override.
    attached = {i: dict(id=old["id"], subId=old["subId"], email=old["email"], flow=flow)
                for i, flow in [(9, "xtls-rprx-vision"), (11, "")]}
    initial = deepcopy(attached)
    sent = []
    original = panel.request

    async def request(method, url, **kwargs):
        if method == "GET" and "/clients/get/" in url:
            rec = deepcopy(panel.client)
            rec["uuid"] = rec.pop("id")
            rec["id"] = 42
            rec.pop("traffic")
            return panel._response({"inboundIds": rec.pop("inboundIds"), "client": rec})
        if method == "GET" and url.endswith("/inbounds/list"):
            return panel._response([{"id": i, "protocol": "vless",
                                     "settings": json.dumps({"clients": [item]})}
                                    for i, item in attached.items()])
        if method == "GET" and "/clients/traffic/" in url:
            return panel._response({"email": old["email"], **old["traffic"]})
        if method == "POST":
            assert url.endswith("/clients/update/v52-account-303%40example.invalid")
            sent.append(json.loads(json.dumps(kwargs["json"])))
            if outcome == "type_error" or ("allowedIPs" in sent[-1] and not isinstance(sent[-1]["allowedIPs"], list)):
                return SimpleNamespace(status_code=200, json=lambda: {
                    "success": False, "msg": "json: cannot unmarshal string into []string"})
            if outcome == "timeout":
                raise TimeoutError("private-provider-data")
            if outcome in ("malformed", "refused", "partial"):
                if outcome == "partial":
                    panel.client.update(sent[-1])
                    attached[11].update(sent[-1])
                flag = "false" if outcome == "malformed" else False
                return SimpleNamespace(status_code=200, json=lambda: {
                    "success": flag, "msg": "inbound 9: private-provider-data"})
            if outcome != "stale":
                panel.client.update(sent[-1])
                panel.inbound_uuid = panel.client["id"]
                for item in attached.values():
                    item.update(sent[-1])
            if outcome == "comment":
                panel.client["comment"] = "operator edit"
            if outcome == "drift":
                panel.client["subId" if kind == "cred" else "id"] = "0aa8a892-32ca-4b58-a6fc-59097737ade3"
            return panel._response(None)
        return await original(method, url, **kwargs)

    monkeypatch.setattr(panel, "request", request)
    callback = _queue(kind)
    now = int(time.time())
    op = _operation()
    sealed = json.loads(decrypt_secret(op["request_cipher"], "hstagent/columns/v1"))["request"]["candidate"]
    expected = {"subId": sealed} if kind == "sub" else sealed
    if kind == "sub":
        assert len(sealed) == 24 and len(old["subId"]) == 36
    assert rotation_service.process_pending(clock=lambda: now)
    assert sent == [expected]
    row = _operation()
    evidence = _select("SELECT evidence_json FROM operation_attempts")[0]
    facts = json.loads(evidence)
    assert facts["generation"] == 1 and facts["ack"] == ack
    assert facts["contract"] == "partial_" + version.replace(".", "_")
    if outcome != "timeout":
        assert facts["http_status"] == 200
    for private in [old["email"], old["id"], old["subId"], "private-provider-data", *expected.values()]:
        assert private not in evidence + row["evidence_json"]
    if outcome == "accepted":
        assert row["state"] == "succeeded" and panel.client == {**old, **expected}
        assert attached == {i: {**item, **expected} for i, item in initial.items()}
        assert facts["target_seen"] and not facts["collateral_changed"]
    else:
        assert row["state"] == "needs_reconciliation"
        assert database.read_account_sub_id(303) == old["subId"]
        assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0] == 0
    _press(callback)
    assert rotation_service.process_pending(clock=lambda: now + 31)
    if outcome == "comment":
        assert _operation()["state"] == "succeeded"
        assert json.loads(_operation()["evidence_json"])["collateral_changed"]
        assert panel.client["comment"] == "operator edit"
    else:
        assert _operation()["state"] == row["state"]
    if outcome == "stale":
        panel.client.update(expected)
        assert rotation_service.process_pending(clock=lambda: now + 121)
        assert _operation()["state"] == "succeeded"
    assert _operation()["generation"] == 1 and sent == [expected]
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1


@pytest.mark.parametrize("change", ["owner", "credential", "inbound", "version"])
def test_native_rotation_fenced_before_post(panel, monkeypatch, change):
    _queue("sub")
    original = panel.request

    async def request(method, url, **kwargs):
        if url.endswith("/server/status"):
            if change == "owner":
                with database.get_db() as conn:
                    conn.execute("UPDATE accounts SET owner_tg_id=102 WHERE id=303")
            if change == "version":
                return panel._response({"panelVersion": "unknown"})
        if "/clients/get/" in url and panel.reads == 1:
            if change == "credential":
                panel.client["subId"] = "operator-changed"
            if change == "inbound":
                panel.client["inboundIds"] = [10]
        return await original(method, url, **kwargs)

    monkeypatch.setattr(panel, "request", request)
    assert rotation_service.process_pending()
    assert panel.writes == 0
    assert _operation()["state"] == ("prepared" if change == "version" else "definite_failure")
    assert database.read_account_sub_id(303) == "original-link"


@pytest.mark.parametrize("version", ["3.13.1", "v3.13.6", "3.13.5-rc1", "3.13.5+custom"])
def test_unreviewed_release_stops_once_before_rotation(panel, version):
    panel.version = version
    ok = _queue("sub")
    rotation_service.process_pending()
    row = _operation()
    assert (row["state"], row["generation"]) == ("definite_failure", 1)
    facts = json.loads(row["evidence_json"])
    assert facts["stage"] == "version" and facts["proof"] == "unsupported_panel_version"
    assert facts["not_applied_proven"] and not facts["wire_write_started"]
    assert "پشتیبانی" in _press(ok).text and "نسخه" in _press(ok).text
    from paid_renewal_delivery import _notice
    with database.get_db() as conn:
        notice, = conn.execute("SELECT * FROM delivery_outbox WHERE purpose='panel_operation_result'")
        data = dict(notice, resource_id=decrypt_secret(notice["resource_id"], "hstagent/columns/v1"))
        assert "نسخه" in _notice(conn, data)["text"]
        assert _notice(conn, dict(data, chat_id=102)) is None
    panel.version = "3.13.5"
    rotation_service.process_pending()
    assert panel.writes == 0 and database.read_account_sub_id(303) == "original-link"
    assert _select("SELECT COUNT(*) FROM operation_attempts")[0] == 1
    assert _select("SELECT COUNT(*) FROM operation_locks WHERE lock_key='account:303'")[0] == 0


@pytest.mark.parametrize("missing", [True, False])
def test_status_unavailable_is_unsent_and_can_recover(panel, monkeypatch, missing):
    import time
    original = panel.request

    async def outage(method, url, **kwargs):
        if url.endswith("/server/status"):
            if missing:
                return panel._response({"xray": {"version": "3.13.5"}})
            raise TimeoutError("synthetic")
        return await original(method, url, **kwargs)

    _queue("sub")
    now = int(time.time())
    monkeypatch.setattr(panel, "request", outage)
    rotation_service.process_pending(clock=lambda: now)
    assert panel.writes == 0 and _operation()["state"] == "prepared"
    facts = json.loads(_select("SELECT evidence_json FROM operation_attempts")[0])
    assert facts["stage"] == "version" and facts["classification"] == "unsent_retryable"
    assert facts["reason"] == "panel_version_unavailable" and not facts["wire_write_started"]
    monkeypatch.setattr(panel, "request", original)
    panel.version = "v3.13.5"
    rotation_service.process_pending(clock=lambda: now + 90)
    assert panel.writes == 1 and _operation()["state"] == "succeeded"
