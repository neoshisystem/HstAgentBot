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
            return panel._response({"nodePending":True,"nodeResults":[{"nodeId":7,"status":"pending"}]})
        return response
    monkeypatch.setattr(panel,"request",pending)
    rotation_service.process_pending(clock=lambda:now)
    assert panel.client["subId"]!=old
    assert _operation()["state"]=="needs_reconciliation"
    assert json.loads(_operation()["evidence_json"])["node_apply_unverified"] is True
    reads=panel.reads
    rotation_service.process_pending(clock=lambda:now+31)
    assert _operation()["state"]=="needs_reconciliation"
    assert panel.reads>=reads and panel.writes==1  # SVC-53 read-only probe
    assert _select("SELECT COUNT(*) FROM delivery_outbox WHERE purpose='panel_operation_result'")[0]==0
