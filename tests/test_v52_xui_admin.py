import asyncio
from panel_adapters.xui_openapi import XUIOpenAPIAdapter

def _guard_offline(monkeypatch):
    import importlib.util
    from pathlib import Path
    helper_path = Path(__file__).with_name("v52_helpers.py")
    spec = importlib.util.spec_from_file_location("_v52_panel_offline_helpers", helper_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    attempts = module.guard_network(monkeypatch)
    return module, attempts

class Response:
    def __init__(self, payload, status=200): self.status_code, self._payload = status, payload
    def json(self): return self._payload

class Session:
    def __init__(self, *responses): self.responses, self.calls = list(responses), []
    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith("/server/status"):
            return Response({"success": True, "obj": {"panelVersion": "3.13.5"}})
        item = self.responses.pop(0)
        if isinstance(item, Exception): raise item
        return item

def client(quota=1000, expiry=1_800_000_000_000, up=2, down=3, enabled=True):
    return {"email": "a@example.test", "enable": enabled, "subId": "sub",
            "totalGB": quota, "expiryTime": expiry, "traffic": {"up": up, "down": down},
            "inboundIds": [1], "comment": "keep", "limitIp": 1, "reset": 0,
            "resetDay": 0, "resetMax": 0, "resetWeekday": 0, "security": "auto",
            "tgId": 123, "password": "pw", "flow": "", "auth": "", "id": "uuid-1",
            "allowedIPs": [], "keepAlive": 0, "limitHwid": 2}

def make(session):
    return XUIOpenAPIAdapter({"id": 3, "raw_url": "https://p.test/custom/panel/api-docs", "auth_cipher": "x"}, session,
                             decryptor=lambda *_: "TOKEN", transaction_probe=lambda: False, account_id_resolver=lambda *_: 303)

def test_admin_adjustments_preserve_unrelated_fields(monkeypatch):
    _, network_attempts = _guard_offline(monkeypatch)
    s = Session(
        Response({"success": True, "obj": client()}), Response({"success": True}),
        Response({"success": True, "obj": client(quota=2048)}),
        Response({"success": True, "obj": client(quota=2048)}), Response({"success": True}),
        Response({"success": True, "obj": client(quota=2048, expiry=1_900_000_000_000)}),
        Response({"success": True, "obj": client(quota=2048, expiry=1_900_000_000_000)}),
        Response({"success": True}),
        Response({"success": True, "obj": {"up": 0, "down": 0, "enable": True}}),
        Response({"success": True, "obj": client(quota=2048, expiry=1_900_000_000_000)}),
    )
    a = make(s)
    quota = asyncio.run(a.set_traffic("a@example.test", "set_quota_bytes", 2048, "op-q"))
    assert quota.state == "success" and s.calls[2][2]["json"] == {"totalGB": 2048}
    expiry = asyncio.run(a.set_expiry("a@example.test", 1_900_000_000, "op-e"))
    assert expiry.state == "success" and s.calls[6][2]["json"] == {"expiryTime": 1_900_000_000_000}
    reset = asyncio.run(a.set_traffic("a@example.test", "reset_usage", None, "op-r"))
    assert reset.state == "success"
    assert s.calls[10][1].endswith("/clients/resetTraffic/a%40example.test")
    assert reset.expected_effect["quota_preserved"] is True

    partial = Session(Response({"success": True, "obj": client()}), Response({"success": True}),
                      Response({"success": True, "obj": client()}))
    failed_readback = asyncio.run(make(partial).set_traffic("a@example.test", "set_quota_bytes", 2048, "op-partial"))
    assert failed_readback.state == "unknown"
    assert network_attempts == []


import pytest

@pytest.mark.parametrize("node_obj", [
    {"nodePending": True},
    {"nodePending": False, "nodeResults": [{"nodeId": 7, "status": "pending", "reason":"timeout"}]},
    {"nodeResults": [{"nodeId": 7, "status": "failed", "reason":"not applied"}]},
    {"nodeResults": [{"nodeId": 7, "status": "unknown"}]},
    {"nodeResults": [{"nodeId": True, "status": "applied"}]},
    {"nodeResults": [{"nodeId": 0, "status": "applied"}]},
    {"nodeResults": [{"nodeId": -3, "status": "applied"}]},
    {"nodeResults": [{"nodeId": 7, "status": "applied"}, {"nodeId": 7, "status": "applied"}]},
    {"nodeResults": None},
    {"deleteOutcome": "pending", "deletePendingReason": "child_delete_pending"},
])
def test_unverified_node_effect_is_not_success_even_if_master_readback_matches(monkeypatch, node_obj):
    _, network_attempts = _guard_offline(monkeypatch)
    s = Session(Response({"success":True,"obj":client()}), Response({"success":True,"obj":node_obj}),
                Response({"success":True,"obj":client(quota=2048)}))
    result=asyncio.run(make(s).set_traffic("a@example.test","set_quota_bytes",2048,"op-node"))
    assert result.state == "unknown"
    assert result.evidence["node_apply_unverified"] is True
    assert len(s.calls)==3
    assert network_attempts==[]


@pytest.mark.parametrize("node_obj", [
    {},
    {"nodePending":False, "nodeResults":[]},
    {"nodeResults":[{"nodeId":7,"status":"applied"},{"nodeId":8,"status":"applied"}]},
])
def test_legacy_and_applied_node_mutations_still_require_readback(monkeypatch,node_obj):
    _, network_attempts = _guard_offline(monkeypatch)
    s=Session(Response({"success":True,"obj":client()}),Response({"success":True,"obj":node_obj}),
              Response({"success":True,"obj":client(quota=2048)}))
    result=asyncio.run(make(s).set_traffic("a@example.test","set_quota_bytes",2048,"op-node"))
    assert result.state=="success"
    assert len(s.calls)==4
    assert network_attempts==[]


def test_multi_inbound_create_pending_node_does_not_deliver(monkeypatch):
    from test_v52_xui_mutations import adapter, create_spec, Session as MutationSession, Response as MutationResponse
    _, attempts = _guard_offline(monkeypatch)
    spec = create_spec(); spec["inbound_ids"] = [7, 8]
    transport = MutationSession(MutationResponse(200,{"success":False,"msg":"Obtain (record not found)"}),
        MutationResponse(200,{"success":True,"obj":{"nodePending":True,"nodeResults":[
            {"nodeId":7,"status":"applied"},{"nodeId":8,"status":"pending"}]}}))
    result=asyncio.run(adapter(transport).create_client(spec))
    assert result.state=="unknown" and result.evidence["node_apply_unverified"] is True
    assert transport.calls[1][2]["json"]["inboundIds"]==[7,8]
    assert len(transport.calls)==2 and attempts==[]


def test_delete_pending_even_if_master_would_show_absent(monkeypatch):
    _, attempts = _guard_offline(monkeypatch)
    s=Session(Response({"success":True,"obj":client()}),Response({"success":True,"obj":{"deleteOutcome":"pending","deletePendingReason":"child_delete_pending"}}),
              Response({"success":False,"msg":"Obtain (record not found)"},200))
    result=asyncio.run(make(s).delete_client("a@example.test","op-delete"))
    assert result.state=="unknown" and result.evidence["node_apply_unverified"] is True
    assert len(s.calls)==2 and attempts==[]


def test_delete_verified_absent_requires_local_readback(monkeypatch):
    _, attempts = _guard_offline(monkeypatch)
    s=Session(Response({"success":True,"obj":client()}),Response({"success":True,"obj":{"deleteOutcome":"verified_absent"}}),
              Response({"success":False,"msg":"Obtain (record not found)"},200))
    result=asyncio.run(make(s).delete_client("a@example.test","op-delete"))
    assert result.state=="success" and len(s.calls)==3 and attempts==[]


def test_bulk_enable_partial_node_result_not_success(monkeypatch):
    _, attempts = _guard_offline(monkeypatch)
    s=Session(Response({"success":True,"obj":client(enabled=False)}),Response({"success":True,"obj":{"changed":1,
              "nodeResults":[{"nodeId":7,"status":"failed"}]}}),Response({"success":True,"obj":client()}))
    result=asyncio.run(make(s).set_client_enabled("a@example.test",True,"op-enable"))
    assert result.state=="unknown" and result.evidence["node_apply_unverified"] is True
    assert len(s.calls)==3 and attempts==[]
