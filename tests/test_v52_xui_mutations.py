import asyncio

import pytest

from panel_adapters.xui_openapi import XUIOpenAPIAdapter


class Response:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload


class Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def adapter(session, *, operation_preflight=lambda *_: True, clock=lambda: 1_700_000_000):
    return XUIOpenAPIAdapter(
        {"id": 1, "raw_url": "https://p.test", "auth_cipher": "C"},
        session, decryptor=lambda *_: "TOKEN", transaction_probe=lambda: False,
        account_id_resolver=lambda *_: 101, operation_preflight=operation_preflight,
        clock=clock,
    )


def wire(enable=True, *, quota=10, expiry=1_800_000_000_000,
         client_id="uuid", inbound_ids=None):
    return {
        "email": "a@example.test", "enable": enable, "subId": "s",
        "totalGB": quota, "expiryTime": expiry, "traffic": {"up": 1, "down": 2},
        "comment": "c", "limitIp": 0, "limitHwid": 0, "reset": 0,
        "resetDay": 0, "resetMax": 0, "resetWeekday": 0,
        "security": "auto", "tgId": 1, "id": client_id,
        "inboundIds": [7] if inbound_ids is None else inbound_ids,
    }


def create_spec():
    return {
        "operation_id": "op-create",
        "email": "a@example.test",
        "quota_mode": "finite",
        "quota_bytes": 10,
        "duration_seconds": 86400,
        "on_first_connect": False,
        "inbound_ids": [7],
        "comment": "c",
        "candidate_credentials": {"uuid": "uuid-create"},
        "enable": True,
    }


def test_create_collision_enable_delete():
    expiry = (1_700_000_000 + 86400) * 1000
    create = Session(
        Response(200, {"success": False, "msg": "Obtain (record not found)"}),
        Response(200, {"success": True}),
        Response(200, {"success": True, "obj": wire(
            quota=10, expiry=expiry, client_id="uuid-create", inbound_ids=[7]
        )}),
        Response(200, {"success": True, "obj": [
            {"id": 7, "settings": {"clients": [
                {"email": "a@example.test", "id": "uuid-create"}
            ]}}
        ]}),
    )
    result = asyncio.run(adapter(create).create_client(create_spec()))
    assert result.state == "success"
    assert [call[0] for call in create.calls] == ["GET", "POST", "GET", "GET"]
    assert create.calls[1][1].endswith("/panel/api/clients/add")
    sent = create.calls[1][2]["json"]
    assert sent["client"]["email"] == "a@example.test"
    assert sent["client"]["id"] == "uuid-create"
    assert sent["client"]["expiryTime"] == expiry
    assert sent["inboundIds"] == [7]
    assert create.calls[-1][1].endswith("/panel/api/inbounds/list")

    enable = Session(
        Response(200, {"success": True, "obj": wire(False)}),
        Response(200, {"success": True, "obj": {"panelVersion": "3.13.5"}}),
        Response(200, {"success": True}),
        Response(200, {"success": True, "obj": wire(True)}),
    )
    result = asyncio.run(adapter(enable).set_client_enabled("a@example.test", True, "op-e"))
    assert result.state == "success"
    assert [call[0] for call in enable.calls] == ["GET", "GET", "POST", "GET"]

    delete = Session(
        Response(200, {"success": True, "obj": wire()}),
        Response(200, {"success": True}),
        Response(200, {"success": False, "msg": "Obtain (record not found)"}),
    )
    result = asyncio.run(adapter(delete).delete_client("a@example.test", "op-d"))
    assert result.state == "success"
    assert [call[0] for call in delete.calls] == ["GET", "POST", "GET"]


def test_create_rejects_existing_identifier_before_mutation():
    s = Session(Response(200, {"success": True, "obj": wire(client_id="foreign-id")}))
    result = asyncio.run(adapter(s).create_client(create_spec()))
    assert result.state == "definite_failure"
    assert result.evidence["reason"] == "external_identifier_conflict"
    assert len(s.calls) == 1 and s.calls[0][0] == "GET"


def test_create_timeout_after_dispatch_is_unknown():
    s = Session(Response(200, {"success": False, "msg": "Obtain (record not found)"}), TimeoutError("simulated lost response"))
    result = asyncio.run(adapter(s).create_client(create_spec()))
    assert result.state == "unknown"
    assert len(s.calls) == 2


def test_mutation_partial_is_unknown():
    s = Session(
        Response(200, {"success": True, "obj": wire()}),
        Response(200, {"success": True, "obj": {"panelVersion": "3.13.5"}}),
        Response(400, {"success": False, "msg": "inbound 7: failed"}),
    )
    result = asyncio.run(adapter(s).set_client_enabled("a@example.test", True, "op-x"))
    assert result.state == "unknown"


@pytest.mark.parametrize("status,message", [
    (404, "Obtain (record not found)"),
    (200, "route not found"),
    (403, "Obtain (record not found)"),
])
def test_unproven_create_absence_never_sends_a_write(status, message):
    session = Session(Response(status, {"success": False, "msg": message}))
    result = asyncio.run(adapter(session).create_client(create_spec()))
    assert result.state == "unknown"
    assert result.evidence["network_call_made"] is False
    assert result.evidence["http_status"] == status
    assert [call[0] for call in session.calls] == ["GET"]


@pytest.mark.parametrize("traffic,expected", [
    ({"up": 0, "down": 0}, 0), ({"up": 7, "down": 4}, 11),
    ({}, None), ({"up": 5}, None), ({"up": -1, "down": 7}, None),
    ({"up": True, "down": 0}, None), ({"up": 0, "down": 0, "email": "other.test"}, None),
])
def test_live_usage_never_invents_a_missing_counter(traffic, expected):
    record = wire()
    record["traffic"] = {"up": -1, "down": 4}
    transport = Session(Response(200, {"success": True, "obj": {"client": record, "inboundIds": [7]}}),
                        Response(200, {"success": True, "obj": traffic}))
    found = asyncio.run(adapter(transport).get_client("a@example.test"))
    assert found.state == "found" and found.client.used_bytes == expected


def test_preserve_renewal_does_not_reset_when_zero_quote_has_live_growth():
    initial = wire(quota=100)
    initial["traffic"] = {"up": 7, "down": 0}
    after = {**initial, "totalGB": 200, "expiryTime": 1_900_000_000_000}
    transport = Session(Response(200, {"success": True, "obj": {"panelVersion": "3.13.0"}}),
                        Response(200, {"success": True, "obj": initial}), Response(200, {"success": True}),
                        Response(200, {"success": True, "obj": after}),
                        Response(200, {"success": True, "obj": {"up": 9, "down": 0}}))
    result = asyncio.run(adapter(transport).extend_client("a@example.test", {
        "quota_mode": "finite", "quota_bytes": 200, "expires_at": 1_900_000_000,
        "used_bytes": 0, "usage_intent": "preserve", "renewal_method": "add_both",
    }, "op", expected_before={"used_bytes": 0}))
    assert result.state == "success"
    assert not any("resetTraffic" in url for _, url, _ in transport.calls)


@pytest.mark.parametrize("allowed,after,state", [
    (False, wire(False), "definite_failure"), (True, wire(False), "success"),
    (True, wire(True), "unknown"), (True, wire(False, inbound_ids=[99]), "unknown"),
    (True, wire(False, client_id="changed"), "unknown"),
])
def test_guarded_disable_readback(allowed, after, state):
    session = Session(Response(200, {"success": True, "obj": wire()}),
                      Response(200, {"success": True, "obj": {"panelVersion": "3.13.5"}}),
                      Response(200, {"success": True}),
                      Response(200, {"success": True, "obj": after}))
    result = asyncio.run(adapter(session).set_client_enabled(
        "a@example.test", False, "op-test", before_write=lambda c, ids: allowed and c.enabled is True and ids == [7]))
    assert result.state == state
    assert [call[0] for call in session.calls] == (["GET", "GET", "POST", "GET"] if allowed else ["GET", "GET"])
    if allowed:
        assert session.calls[2][1].endswith("/clients/bulkDisable")


@pytest.mark.parametrize("report", [{"changed": 0}, {"changed": True},
                                    {"changed": 1, "skipped": [{"email": "private"}]}])
def test_bulk_disable_incomplete_is_not_acknowledged(report):
    session = Session(Response(200, {"success": True, "obj": wire()}),
                      Response(200, {"success": True, "obj": {"panelVersion": "3.13.5"}}),
                      Response(200, {"success": True, "obj": report}))
    result = asyncio.run(adapter(session).set_client_enabled(
        "a@example.test", False, "op-test", before_write=lambda *_: True))
    assert result.state == "unknown" and result.evidence["ack"] == "bulk_incomplete"
    assert session.calls[2][2]["json"] == {"emails": ["a@example.test"]}
    assert "private" not in str(result.evidence) and len(session.calls) == 3
