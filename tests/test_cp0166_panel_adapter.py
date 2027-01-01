"""CP0166 WP-03/WP-04 synthetic acceptance: lifecycle, capacity, adapter.

No network, no live panel: in-memory SQLite and scripted fake transports.
"""
import asyncio
import json
import sqlite3

import pytest

from capacity_service import (
    CapacityFull, CapacityUnavailable, expire_stale_reservations, reserve_capacity,
)
from eligibility_service import (
    can_renew_existing, can_sell_new, lifecycle_policy, panel_type_support,
    plan_terms_decision, sale_decision,
)
from panel_adapters.credentials import CredentialFormatError, classify_panel_credential
from panel_adapters.models import panel_version_support
from panel_adapters.xui_openapi import XUIOpenAPIAdapter
from panel_admin_ui import lifecycle_flags
from panel_inbound_picker import _listing
from panel_provisioning_service import resolve_sellable_inbound_ids, sellable_inbound_ids


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE panels(id INTEGER PRIMARY KEY, lifecycle TEXT, is_hidden INT DEFAULT 0,
            max_clients INT DEFAULT 0, for_end_users INT DEFAULT 1, for_reps INT DEFAULT 1,
            access_type TEXT DEFAULT 'public', min_rep_rank INT DEFAULT 0,
            min_user_rank INT DEFAULT 0, panel_type TEXT DEFAULT '3x-ui',
            username_strategy TEXT DEFAULT 'numeric_id_random');
        CREATE TABLE representatives(id INTEGER PRIMARY KEY, parent_rep_id INT, tier TEXT DEFAULT 'normal');
        CREATE TABLE panel_rep_assignments(panel_id INT, rep_id INT, effect TEXT,
            include_sub_reps INT DEFAULT 1, PRIMARY KEY(panel_id,rep_id));
        CREATE TABLE pricing_plans(plan_code TEXT PRIMARY KEY, is_active INT DEFAULT 1,
            for_end_users INT DEFAULT 1, for_reps INT DEFAULT 1,
            sale_status TEXT DEFAULT 'active', panel_scope TEXT DEFAULT 'all',
            gb REAL DEFAULT 20, days INT DEFAULT 30);
        CREATE TABLE plan_panels(plan_code TEXT, panel_id INT, allowed INT,
            PRIMARY KEY(plan_code,panel_id));
        CREATE TABLE tier_policies(actor_type TEXT, tier_code TEXT, rank INT,
            PRIMARY KEY(actor_type,tier_code));
        CREATE TABLE payment_orders(order_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE capacity_reservations(reservation_id TEXT PRIMARY KEY,
            order_id TEXT UNIQUE, panel_id INT, account_id INT, state TEXT, expires_at INT);
        CREATE TABLE accounts(id INTEGER PRIMARY KEY, panel_id INT, email TEXT);
        CREATE TABLE panel_operations(operation_id TEXT PRIMARY KEY, order_id TEXT,
            panel_id INT, account_id INT, kind TEXT, state TEXT);
        INSERT INTO panels(id,lifecycle) VALUES(1,'active');
        INSERT INTO pricing_plans(plan_code) VALUES('p1');
    """)
    return conn


# --- SVC-30 lifecycle -------------------------------------------------------
@pytest.mark.parametrize("lifecycle,hidden,sales,renewals", [
    ("active", 0, True, True), ("capacity", 0, False, True),
    ("sold_out", 0, False, True), ("hidden", 0, False, True),
    ("active", 1, False, True), ("capacity", 1, False, True),
    ("drain", 0, False, False), ("maintenance", 0, False, False),
    ("drain", 1, False, False), ("bogus", 0, False, False),
])
def test_lifecycle_matrix(lifecycle, hidden, sales, renewals):
    policy = lifecycle_policy(lifecycle, is_hidden=bool(hidden))
    assert policy["new_sales"] is sales and policy["renewals"] is renewals
    conn = _conn()
    conn.execute("UPDATE panels SET lifecycle=?,is_hidden=? WHERE id=1", (lifecycle, hidden))
    assert can_sell_new(conn, panel_id=1, plan_code="p1", actor_type="end_user") is sales
    assert can_renew_existing(conn, panel_id=1, actor_type="end_user") is renewals


def test_lifecycle_flags_display_spellings():
    assert lifecycle_flags("capacity")["renewals"] is True
    assert lifecycle_flags("hidden")["renewals"] is True
    assert lifecycle_flags("hidden", stored_lifecycle="maintenance")["renewals"] is False
    with pytest.raises(ValueError):
        lifecycle_flags("nope")


# --- SVC-05/08/29 sale decision ---------------------------------------------
def test_sale_decision_reasons_and_unlimited_plan():
    conn = _conn()
    conn.execute("UPDATE pricing_plans SET for_reps=0,gb=0 WHERE plan_code='p1'")
    decision = sale_decision(conn, panel_id=1, plan_code="p1", actor_type="rep")
    assert decision["sellable"] is False
    assert "plan_audience_mismatch" in decision["reasons"]
    assert plan_terms_decision({"gb": 0, "days": 30})["unlimited"] is True
    assert plan_terms_decision({"gb": 0, "days": 30})["issuable"] is True
    conn.execute("UPDATE panels SET panel_type='marzban' WHERE id=1")
    assert "panel_type_unsupported" in sale_decision(
        conn, panel_id=1, plan_code="p1", actor_type="end_user")["reasons"]
    # Manual/pool still sells from stock, but is not mintable at sale time.
    conn.execute("UPDATE panels SET panel_type='manual' WHERE id=1")
    decision = sale_decision(conn, panel_id=1, plan_code="p1", actor_type="end_user")
    assert decision["sellable"] is True and decision["mintable"] is False
    assert panel_type_support("hiddify")["supported"] is False
    assert panel_type_support("hiddify")["how_fa"]


# --- SVC-42/47 capacity ------------------------------------------------------
def test_capacity_ttl_stale_expiry_and_near_cap_freshness():
    conn = _conn()
    conn.execute("UPDATE panels SET max_clients=1 WHERE id=1")
    conn.execute("INSERT INTO payment_orders VALUES('o1','expired')")
    result = reserve_capacity(conn, reservation_id="r1", order_id="o1", panel_id=1,
                              snapshot_count=0, snapshot_at=1000, now=1000, ttl_seconds=60)
    assert result["expires_at"] == 1060
    # Stale snapshot near the cap must re-observe, not oversell the last slot.
    with pytest.raises(CapacityUnavailable):
        reserve_capacity(conn, reservation_id="r2", order_id="o2", panel_id=1,
                         snapshot_count=0, snapshot_at=1000, now=1100)
    # Expired + terminal order releases; the slot can be sold again.
    assert expire_stale_reservations(conn, now=2000) == 1
    reserve_capacity(conn, reservation_id="r3", order_id="o3", panel_id=1,
                     snapshot_count=0, snapshot_at=2000, now=2000)


def test_capacity_no_double_count_visible_or_reserved_operation():
    conn = _conn()
    conn.execute("UPDATE panels SET max_clients=2 WHERE id=1")
    conn.execute("INSERT INTO accounts VALUES(7,1,'seen@example.test')")
    conn.execute("INSERT INTO panel_operations VALUES('op1','o1',1,7,'create_client','dispatching')")
    conn.execute("INSERT INTO capacity_reservations VALUES('r0','o0',1,NULL,'active',9999)")
    conn.execute("INSERT INTO accounts VALUES(8,1,'other@example.test')")
    conn.execute("INSERT INTO panel_operations VALUES('op2','o0',1,8,'create_client','prepared')")
    # snapshot already shows seen@ (1) + active reservation r0 (1) = full;
    # neither operation may be counted a second time.
    with pytest.raises(CapacityFull):
        reserve_capacity(conn, reservation_id="r1", order_id="o9", panel_id=1,
                         snapshot_count=1, snapshot_at=100, now=100,
                         visible_client_emails={"seen@example.test"})


def test_expired_reservation_with_unknown_operation_keeps_slot():
    conn = _conn()
    conn.execute("INSERT INTO payment_orders VALUES('o1','expired')")
    conn.execute("INSERT INTO capacity_reservations VALUES('r1','o1',1,NULL,'active',10)")
    conn.execute("INSERT INTO panel_operations VALUES('op1','o1',1,NULL,'create_client','needs_reconciliation')")
    assert expire_stale_reservations(conn, now=100) == 0


# --- SVC-32 inbound metadata -------------------------------------------------
def test_inbound_listing_metadata_and_sellable_set():
    listing = _listing({"state": "found", "panel_id": 3, "inbounds": [
        {"id": 7, "enable": True, "protocol": "vless", "remark": "DE", "port": 443,
         "node_id": 71, "node_name": "node-a", "transport": "tcp"},
        {"id": 8, "enable": True, "protocol": "trojan", "remark": "DE", "port": 8443,
         "node_id": 82, "transport": "ws"},
    ]}, 3)
    assert listing[7]["port"] == 443 and listing[7]["node_name"] == "node-a"
    assert listing[7]["sellable"] is True and listing[8]["sellable"] is False
    rows = [{"id": 8, "enable": True, "protocol": "trojan"},
            {"id": 7, "enable": True, "protocol": "vless"}]
    assert sellable_inbound_ids(rows) == (7,)
    assert resolve_sellable_inbound_ids({}, rows) == (7,)
    with pytest.raises(Exception):
        resolve_sellable_inbound_ids({"default_inbound_ids_json": "[8]"}, rows)


# --- SVC-41 version contract -------------------------------------------------
def test_panel_version_support():
    assert panel_version_support("v3.13.0")["support"] == "supported"
    assert panel_version_support("3.11.0")["support"] == "legacy_limited_independent_only"
    assert panel_version_support("3.11.0", multi_node=True)["mutations_allowed"] is False
    assert panel_version_support("3.12.0")["mutations_allowed"] is False
    assert panel_version_support(None)["mutations_allowed"] is False


# --- SVC-65 credentials ------------------------------------------------------
def test_credential_colon_space_and_2fa():
    cred = classify_panel_credential("admin:p:a:ss word")
    assert (cred.username, cred.password) == ("admin", "p:a:ss word")
    cred = classify_panel_credential(json.dumps({"username": "ad:min", "password": "p: ss"}))
    assert (cred.username, cred.password) == ("ad:min", "p: ss")
    assert classify_panel_credential(cred.secret) == cred
    with pytest.raises(CredentialFormatError):
        classify_panel_credential(json.dumps(
            {"username": "u", "password": "p", "twoFactorCode": "123456"}))


# --- SVC-54/55 adapter -------------------------------------------------------
class _Response:
    def __init__(self, status, payload, headers=None):
        self.status_code, self._payload, self.headers = status, payload, headers or {}

    def json(self):
        return self._payload


class _Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def _adapter(session, secret="TOKEN", clock=lambda: 1_700_000_000):
    return XUIOpenAPIAdapter(
        {"id": 1, "raw_url": "https://p.test", "auth_cipher": "C"}, session,
        decryptor=lambda *_: secret, transaction_probe=lambda: False,
        account_id_resolver=lambda *_: 101, clock=clock)


def test_session_refresh_retries_safe_get_once_not_mutation():
    login = _Response(200, {"success": True}, {"Set-Cookie": "session=abc; Path=/"})
    session = _Session(
        login,
        _Response(401, {"success": False, "msg": "unauthorized"}),
        _Response(200, {"success": True}, {"Set-Cookie": "session=def; Path=/"}),
        _Response(200, {"success": True, "obj": []}),
    )
    adapter = _adapter(session, secret="admin:pass")
    assert asyncio.run(adapter.list_inbounds()) == []
    assert [c[0] for c in session.calls] == ["POST", "GET", "POST", "GET"]

    session = _Session(
        _Response(200, {"success": True}, {"Set-Cookie": "session=abc; Path=/"}),
        _Response(401, {"success": False, "msg": "unauthorized"}),
        _Response(200, {"success": True}, {"Set-Cookie": "session=def; Path=/"}),
    )
    adapter = _adapter(session, secret="admin:pass")
    result = asyncio.run(adapter._request("POST", "clients/bulkAdjust", json_body={}))
    assert result.status_code == 401  # mutation never blindly resent
    assert [c[0] for c in session.calls] == ["POST", "POST", "POST"]


def _wire(quota=10, expiry=1_800_000_000, enable=True, up=2, down=3):
    return {"email": "a@example.test", "enable": enable, "subId": "s",
            "totalGB": quota, "expiryTime": expiry * 1000,
            "traffic": {"up": up, "down": down}, "comment": "keep", "limitIp": 1,
            "reset": 0, "resetDay": 0, "resetMax": 0, "resetWeekday": 0,
            "security": "auto", "tgId": 1, "id": "uuid-1"}


def test_bulk_adjust_shift_and_auto_reenable_after_depletion():
    # Quota-depleted + auto-disabled: shift from old expiry, auto re-enable.
    session = _Session(
        _Response(200, {"success": True, "obj": _wire(quota=10, up=10, down=0, enable=False)}),
        _Response(200, {"success": True, "obj": {"adjusted": 1}}),
        _Response(200, {"success": True, "obj": _wire(
            quota=15, up=10, down=0, enable=True, expiry=1_800_000_000 + 86400)}),
    )
    result = asyncio.run(_adapter(session).add_traffic_and_days("a@example.test", 5, 1))
    assert result.state == "success"
    assert result.evidence["auto_reenabled_after_depletion"] is True
    assert result.expected_effect["expires_at"] == 1_800_000_000 + 86400


def test_bulk_adjust_manual_disable_stays_disabled():
    session = _Session(
        _Response(200, {"success": True, "obj": _wire(enable=False)}),
        _Response(200, {"success": True, "obj": {"adjusted": 1}}),
        _Response(200, {"success": True, "obj": _wire(quota=15, enable=True)}),
    )
    result = asyncio.run(_adapter(session).add_traffic_and_days("a@example.test", 5, 0))
    assert result.state == "unknown"  # unexpected re-enable is not success


def test_list_inbounds_metadata_and_node_ack_coverage():
    session = _Session(_Response(200, {"success": True, "obj": [
        {"id": 7, "remark": "DE", "protocol": "vless", "port": 443, "enable": True,
         "nodeId": 71, "nodeName": "node-a",
         "streamSettings": json.dumps({"network": "tcp", "security": "reality"})},
    ]}))
    rows = asyncio.run(_adapter(session).list_inbounds())
    assert rows[0]["node_id"] == 71 and rows[0]["transport"] == "tcp"
    assert rows[0]["sellable"] is True

    class R:
        payload = {"success": True, "obj": {"nodePending": False, "nodeResults": [
            {"nodeId": 71, "status": "applied"}]}}
    assert XUIOpenAPIAdapter._node_apply_unverified(R(), [71]) is False
    assert XUIOpenAPIAdapter._node_apply_unverified(R(), [71, 82]) is True
    R.payload = {"success": True, "obj": {}}
    assert XUIOpenAPIAdapter._node_apply_unverified(R(), [71]) is True
    assert XUIOpenAPIAdapter._node_apply_unverified(R()) is False
