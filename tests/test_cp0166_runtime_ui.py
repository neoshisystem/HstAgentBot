"""CP0166 worker package D (WP06-WP09) synthetic regression tests.

No live panel/bot/DB: in-memory SQLite and fake transports only.
"""
import asyncio
import base64
import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _crypto_key(monkeypatch):
    monkeypatch.setenv(
        "BACKUP_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="))


def _callbacks(page):
    markup = page.reply_markup
    if markup is None:
        return []
    return [b.callback_data for row in markup.inline_keyboard for b in row]


# --- SVC-34: no price-chain leak, service spec present -----------------------
def test_preview_buy_hides_price_chain_and_shows_spec():
    import checkout_ui
    quote = {
        "quote_id": "a" * 32, "amount_toman": 90000, "purpose": "vpn_buy",
        "price_edges": [
            {"seller_key": "root", "buyer_key": "rep:7", "price_toman": 50000},
            {"seller_key": "rep:7", "buyer_key": "user:42", "price_toman": 90000},
        ],
        "snapshot": {"spec": {"panel_name": "P1", "days": 30, "gb": 50,
                              "inbound_name": "vless-ws", "location": "DE",
                              "payer_tg_id": 42}},
    }
    page = checkout_ui.preview_buy({"actor_tg_id": 42, "persona": "user"},
                                   "50gb_30d", quote=quote)
    assert "root" not in page.text and "rep:7" not in page.text
    assert "50,000" not in page.text and "90,000" in page.text
    assert "30 روز" in page.text and "vless-ws" in page.text and "DE" in page.text


def test_coupon_terms_distinguish_percent_cap_fixed():
    from checkout_coupon_ui import coupon_terms_fa
    percent = coupon_terms_fa({"discount_percent": 20, "cap_toman": 10000})
    assert any("20٪" in line for line in percent)
    assert any("سقف" in line and "10,000" in line for line in percent)
    fixed = coupon_terms_fa({"discount_toman": 5000})
    assert any("مبلغ ثابت" in line for line in fixed)


# --- SVC-36/10: order detail actions + notice contract + pagination ----------
def test_order_detail_has_registered_actions():
    import checkout_ui
    import v52_router
    order = {"order_id": "ord1", "quote_id": "b" * 32, "purpose": "vpn_buy",
             "amount_toman": 1000, "status": "awaiting_payment",
             "actor_tg_id": 42}
    page = checkout_ui._render_order({"actor_tg_id": 42}, order, "rejected",
                                     "not_started", "not_started",
                                     "v52:orders:1", "user")
    callbacks = _callbacks(page)
    assert f"v52:order:{'b' * 32}" in callbacks
    support = v52_router.route_callback("v52:sorder:1:ord1")
    assert "v52:sorder:1:ord1" in callbacks
    assert support.handler == "purchase_support" and support.params == {"page": 1, "order_id": "ord1"}
    assert "v52:newticket" not in callbacks
    for row in page.reply_markup.inline_keyboard:
        for item in row:
            if item.callback_data is None:
                assert item.copy_text.text == "ord1"
            else:
                assert isinstance(v52_router.route_callback(item.callback_data), v52_router.Route), item.callback_data


def test_order_notice_recipients_no_config_for_seller_parent():
    import checkout_ui
    recipients = checkout_ui.order_notice_recipients(
        {"order_id": "o1", "actor_tg_id": 42, "status": "completed"},
        seller_tg_id=7, parent_tg_id=8, root_tg_id=1)
    by_audience = {r["audience"]: r for r in recipients}
    assert by_audience["buyer"]["include_config"] is True
    assert by_audience["seller"]["include_config"] is False
    assert by_audience["parent_stats"]["include_config"] is False
    assert "root_failure" not in by_audience
    window = checkout_ui.order_page_window(60, 3, page_size=25)
    assert window == {"page": 3, "pages": 3, "offset": 50, "limit": 25, "total": 60}


# --- SVC-38: visible-disabled menus + sellable reasons -----------------------
def test_unknown_menu_item_stays_visible_disabled(monkeypatch):
    import database
    import v52_ui_policy
    from telegram import InlineKeyboardButton
    monkeypatch.setattr(database, "v52_feature_available", lambda feature: False)
    rows = v52_ui_policy.available_menu_rows(
        [[InlineKeyboardButton("بخش تازه", callback_data="v52:brandnewthing")]],
        persona="user")
    assert rows and "غیرفعال" in rows[0][0].text
    assert rows[0][0].callback_data == "v52:featurehelp:unavailable"


def test_service_sellable_token_only_panel_and_plan_mapping():
    import v52_ui_policy
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE panels(id INTEGER PRIMARY KEY,lifecycle TEXT,is_hidden INT,"
        "for_end_users INT,panel_type TEXT,raw_url TEXT,auth_cipher TEXT,"
        "api_token_cipher TEXT,default_inbound_ids_json TEXT);"
        "CREATE TABLE pricing_plans(plan_code TEXT,sale_status TEXT);"
        "CREATE TABLE plan_panels(plan_code TEXT,panel_id INT,allowed INT);"
        "INSERT INTO panels VALUES(1,'active',0,1,'3x-ui','https://p.example','',"
        "'cipher','[3]');")
    ready, reasons = v52_ui_policy.service_sellable_reasons(conn)
    # Token-only credential counts; no plan/panel mapping row is required
    # (panel_scope='all' plans sell unmapped), so the menu stays enabled.
    assert ready and reasons == []
    conn.execute("UPDATE panels SET api_token_cipher=''")
    ready, reasons = v52_ui_policy.service_sellable_reasons(conn)
    assert not ready and reasons  # credential removed -> visible-disabled


# --- SVC-43/27: bot callbacks + inventory ------------------------------------
def test_bot_list_and_delete_callbacks_are_registered():
    import bot_admin_ui
    import v52_router
    ctx = {"actor_tg_id": 1, "persona": "admin", "is_root": True}
    # _root checks persona/actor against config; use its own predicate shape.
    page = bot_admin_ui.build_bots_page(
        ctx, [{"bot_id": 9001, "status": "disabled", "is_primary": 0, "rep_id": 7}])
    detail = bot_admin_ui.build_bot_detail_page(
        ctx, {"bot_id": 9001, "status": "disabled", "is_primary": 0,
              "username": "x_bot", "revision": 2})
    for callback in _callbacks(page) + _callbacks(detail):
        assert isinstance(v52_router.route_callback(callback), v52_router.Route), callback
    inventory = v52_router.callback_inventory()
    assert inventory and all(item["handler"] and item["scope"] for item in inventory)


# --- SVC-60: expiry fallback to primary bot, enable=0 covered -----------------
def _expiry_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE scheduled_jobs(job_key TEXT PRIMARY KEY,kind TEXT,due_at INT,"
        "state TEXT,lease_token TEXT,lease_until INT,result_json TEXT);"
        "CREATE TABLE accounts(id INT PRIMARY KEY,owner_tg_id INT,expiry_time INT,"
        "seller_key TEXT,deleted_at INT,enable INT,account_code TEXT,email TEXT,rep_id INT);"
        "CREATE TABLE bot_registry(bot_id INT PRIMARY KEY,is_primary INT,rep_id INT,status TEXT);"
        "CREATE TABLE delivery_outbox(id INTEGER PRIMARY KEY,event_key TEXT,bot_id INT,"
        "chat_id INT,thread_id INT,purpose TEXT,resource_type TEXT,resource_id TEXT,"
        "state TEXT,attempts INT,next_attempt_at INT,lease_token TEXT,lease_until INT,"
        "last_error_code TEXT,message_id INT,"
        "UNIQUE(event_key,bot_id,chat_id,purpose));"
        "INSERT INTO scheduled_jobs VALUES('expiry_warning:5:2026-01-01',"
        "'expiry_warning',0,'running','tok',9999999999,NULL);"
        # seller bot 200 inactive; primary 100 active; account quota-disabled
        "INSERT INTO bot_registry VALUES(100,1,NULL,'active');"
        "INSERT INTO bot_registry VALUES(200,0,7,'disabled');"
        "INSERT INTO accounts VALUES(5,42,2000000000,'rep:7',NULL,0,'A5','a@x',7);")
    return conn


def test_expiry_warning_falls_back_to_primary_bot():
    import expiry_delivery
    conn = _expiry_conn()
    warning = {"job_key": "expiry_warning:5:2026-01-01", "lease_token": "tok",
               "account_id": 5, "expiry_time": 2000000000, "tehran_date": "2026-01-01"}
    staged, reason = expiry_delivery.stage_warning_result(conn, warning, now=1000)
    assert staged and reason == "staged_primary_fallback"
    row = conn.execute("SELECT bot_id,chat_id FROM delivery_outbox").fetchone()
    assert (row[0], row[1]) == (100, 42)


# --- SVC-61: outbox dead-letter + safe requeue --------------------------------
def test_outbox_dead_letter_and_requeue_rules():
    import outbox_service
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE delivery_outbox(id INTEGER PRIMARY KEY,event_key TEXT,bot_id INT,"
        "chat_id INT,thread_id INT,purpose TEXT,resource_type TEXT,resource_id TEXT,"
        "state TEXT,attempts INT,next_attempt_at INT,lease_token TEXT,lease_until INT,"
        "last_error_code TEXT,message_id INT);"
        "INSERT INTO delivery_outbox VALUES(1,'e1',100,42,NULL,'order','order','x',"
        "'delivery_blocked',3,0,NULL,NULL,'telegram_forbidden',NULL);"
        "INSERT INTO delivery_outbox VALUES(2,'e2',100,42,NULL,'order','order','y',"
        "'delivery_unknown',1,0,NULL,NULL,'send_timeout',NULL);")
    summary = outbox_service.dead_letter_summary(conn)
    assert {row["id"] for row in summary} == {1, 2}
    assert outbox_service.requeue_delivery(conn, delivery_id=1, now=10)["state"] == "pending"
    assert outbox_service.requeue_delivery(conn, delivery_id=1, now=11)["replayed"] is True
    with pytest.raises(outbox_service.OutboxError):
        outbox_service.requeue_delivery(conn, delivery_id=2, now=10)
    assert outbox_service.requeue_delivery(
        conn, delivery_id=2, now=10, proof_not_delivered=True)["state"] == "pending"


# --- SVC-62: root support photo/document --------------------------------------
def test_support_photo_decision_root_and_document():
    from support_workflows import photo_attachment_decision
    photo = SimpleNamespace(file_id="ph1", file_size=1000)
    message = SimpleNamespace(photo=[photo], document=None, caption="سلام")
    assert photo_attachment_decision({"persona": "admin"}, "support_reply",
                                     message) == ("ph1", "سلام")
    doc = SimpleNamespace(file_id="doc1", mime_type="image/png", file_size=10)
    message = SimpleNamespace(photo=[], document=doc, caption="")
    assert photo_attachment_decision({"persona": "user"}, "support_ticket_body",
                                     message)[0] == "doc1"
    bad = SimpleNamespace(file_id="d2", mime_type="application/pdf", file_size=10)
    with pytest.raises(ValueError):
        photo_attachment_decision({"persona": "admin"}, "support_reply",
                                  SimpleNamespace(photo=[], document=bad, caption=""))
    with pytest.raises(PermissionError):
        photo_attachment_decision({"persona": "admin"}, "receipt", message)


# --- SVC-40/52: gateway partial contract + health ------------------------------
def test_gateway_partial_failure_is_retryable_503(monkeypatch):
    import gateway_service
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    token = "t" * 48
    conn.executescript(
        "CREATE TABLE subscription_profiles(profile_id INT PRIMARY KEY,owner_tg_id INT,"
        "token_hash TEXT,enabled INT,deleted_at INT);"
        "CREATE TABLE subscription_profile_accounts(profile_id INT,account_id INT,"
        "sort_order INT,added_at INT);"
        "CREATE TABLE accounts(id INT PRIMARY KEY,owner_tg_id INT,rep_id INT,"
        "deleted_at INT,panel_id INT,credential_revision TEXT,email TEXT);")
    conn.execute("INSERT INTO subscription_profiles VALUES(1,42,?,1,NULL)",
                 (hashlib.sha256(token.encode()).hexdigest(),))
    for aid in (11, 12):
        conn.execute("INSERT INTO accounts VALUES(?,42,NULL,NULL,1,'r1',?)",
                     (aid, f"a{aid}@x"))
        conn.execute("INSERT INTO subscription_profile_accounts VALUES(1,?,0,0)", (aid,))
    monkeypatch.setattr(gateway_service.domain_service, "active_domain_rep",
                        lambda conn, host: None)
    monkeypatch.setattr(gateway_service.domain_service, "resolve_profile_host",
                        lambda conn, profile, host, canonical: True)

    async def partial(accounts, factory, **kwargs):
        return ["vless://synthetic@example.invalid"], 1
    monkeypatch.setattr(gateway_service, "collect_configs", partial)
    result = asyncio.run(gateway_service.resolve_subscription_request(
        conn, token, "sub.example", canonical_host="sub.example",
        adapter_factory=object()))
    assert result.status == 503 and result.body == b""
    assert result.outcome == "partial_failure_retryable"


def test_gateway_health_and_ready_endpoints():
    import sub_gateway
    from aiohttp.test_utils import TestClient, TestServer

    async def exercise():
        conn = sqlite3.connect(":memory:")
        app = sub_gateway.create_app(db_factory=lambda: conn,
                                     adapter_factory=object(),
                                     canonical_host="sub.example")
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            health = await client.get("/healthz")
            assert health.status == 200
            assert (await health.json())["independent_of_polling"] is True
            ready = await client.get("/readyz")
            assert ready.status == 503
            assert (await ready.json())["reason"] == "subscription_schema_unavailable"
            conn.executescript(
                "CREATE TABLE subscription_profiles(profile_id,token_hash,enabled,deleted_at,owner_tg_id);"
                "CREATE TABLE subscription_profile_accounts(profile_id,account_id,sort_order,added_at);"
                "CREATE TABLE accounts(id,panel_id,credential_revision);"
                "CREATE TABLE sub_domains(hostname,status);"
            )
            assert (await client.get("/readyz")).status == 200
            unconfigured = sub_gateway.create_app(db_factory=lambda: conn, canonical_host="")
            async with TestClient(TestServer(unconfigured)) as unconfigured_client:
                ready = await unconfigured_client.get("/readyz")
                assert ready.status == 503
                assert (await ready.json())["reason"] == "canonical_host_invalid"
        finally:
            await client.close()
    asyncio.run(exercise())


def test_installer_has_gateway_unit_health_and_backup_timer():
    text = open(os.path.join(os.path.dirname(__file__), "..",
                             "scripts", "hstagentbot-installer.sh")).read()
    assert "sub_gateway.py" in text and "-gateway.service" in text
    assert "/healthz" in text and "/readyz" in text and "--gateway-external" in text
    assert "-backup.timer" in text and "OnCalendar=daily" in text
    assert "SUB_GATEWAY_BIND" in text and "127.0.0.1:8088" in text


# --- SVC-56/23: worker supervision ---------------------------------------------
def test_worker_supervision_restarts_then_fails_closed():
    import runtime_workers

    async def exercise():
        app = SimpleNamespace(bot_data={})
        calls = {"n": 0}
        alarms = []

        async def broken():
            calls["n"] += 1
            raise ValueError("synthetic")

        state = runtime_workers.start(
            app, [("broken", broken)], restart_limit=2, backoff_seconds=0.01,
            on_failure=lambda name, err, health: alarms.append((name, err)))
        await asyncio.gather(*state["tasks"])
        assert calls["n"] == 3  # initial + 2 restarts
        assert runtime_workers.health(app)["broken"]["status"] == "failed"
        assert not runtime_workers.workers_ready(app, ["broken"])
        assert alarms and alarms[0] == ("broken", "ValueError")
        await runtime_workers.stop(app)
    asyncio.run(exercise())


# --- SVC-57/66: scheduler retry, retention dry-run ------------------------------
def _jobs_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE scheduled_jobs(job_key TEXT PRIMARY KEY,kind TEXT,due_at INT,"
        "state TEXT,lease_token TEXT,lease_until INT,result_json TEXT);"
        "CREATE TABLE delivery_outbox(id INT PRIMARY KEY,state TEXT,next_attempt_at INT);")
    return conn


def test_scheduler_failed_job_retries_with_backoff_then_dead_letters():
    import scheduler_service
    conn = _jobs_conn()
    spec = {"kind": "report", "target": "daily", "period": "2026-01-01", "due_at": 0}

    def boom(_spec):
        raise RuntimeError("synthetic")

    now = 1000
    for attempt in (1, 2, 3):
        outcomes = scheduler_service.run_due_jobs(
            conn, [spec], handlers={"report": boom}, now=now)
        assert outcomes[0]["attempts"] == attempt
        now += scheduler_service.JOB_RETRY_BACKOFF_SECONDS * attempt + 1
    assert outcomes[0]["dead_letter"] is True
    outcomes = scheduler_service.run_due_jobs(
        conn, [spec], handlers={"report": boom}, now=now + 10_000_000)
    assert outcomes[0]["state"] == "already_claimed_or_not_due"


def test_retention_dry_run_preserves_user_financial_records():
    import scheduler_service
    conn = _jobs_conn()
    conn.execute("INSERT INTO delivery_outbox VALUES(1,'sent',0)")
    conn.execute("INSERT INTO scheduled_jobs VALUES('k','report',0,'complete',NULL,NULL,NULL)")
    now = 200 * 86400
    plan = scheduler_service.retention_plan(conn, now=now)
    assert plan["dry_run"] and plan["sent_outbox_candidates"] == 1
    assert "financial_ledger" in plan["preserved"]
    result = scheduler_service.apply_retention(conn, now=now)  # no confirm
    assert result["applied"] is False
    assert conn.execute("SELECT COUNT(*) FROM delivery_outbox").fetchone()[0] == 1
    result = scheduler_service.apply_retention(conn, now=now, confirm=True)
    assert result["deleted_sent_outbox"] == 1 and result["deleted_complete_jobs"] == 1


def test_backup_quarantine_bounds_corrupt_archives(tmp_path):
    import backup
    for index in range(5):
        path = tmp_path / f"agent_bot_backup_2026010{index}_000000.tar.gz.enc"
        path.write_bytes(b"corrupt")
        os.utime(path, (1000 + index, 1000 + index))
    report = backup.quarantine_corrupt_backups(str(tmp_path), keep_corrupt=2)
    assert report["corrupt_total"] == 5 and len(report["quarantined"]) == 3
    remaining = [p for p in tmp_path.iterdir() if p.is_file()]
    assert len(remaining) == 2  # newest corrupt kept, none deleted
    assert len(list((tmp_path / "quarantine").iterdir())) == 3


# --- SVC-21/63: evidence redaction + HTTP warning -------------------------------
def test_redact_evidence_scans_values_not_only_keys():
    from readiness_evidence import redact_evidence
    evidence = {"detail": "see https://sub.example/s/abcdef0123456789abcdef0123456789",
                "reason": "vless://uuid@example.invalid:443",
                "token": "should-not-survive", "host": "sub.example",
                "nested": [{"note": "id 12345678-1234-1234-1234-123456789abc"}]}
    redacted = redact_evidence(evidence)
    blob = json.dumps(redacted)
    assert "abcdef0123456789" not in blob and "vless://" not in blob
    assert "should-not-survive" not in blob and "12345678-1234" not in blob
    assert redacted["host"] == "sub.example"


def test_http_panel_warning_loopback_vs_remote():
    from panel_adapters.url_parser import http_panel_warning, parse_panel_url
    remote = http_panel_warning("http://panel.example:2053")
    assert remote["requires_confirmation"] is True and remote["warning_fa"]
    loopback = http_panel_warning("http://127.0.0.1:2053")
    assert loopback["requires_confirmation"] is False and loopback["is_loopback"]
    assert http_panel_warning("https://panel.example")["warning_fa"] is None
    with pytest.raises(ValueError):
        parse_panel_url("http://panel.example").require_http_confirmation(False)
    parse_panel_url("http://panel.example").require_http_confirmation(True)


# --- SVC-59: safe deletion quarantine -------------------------------------------
def test_delete_bot_user_quarantines_accounts_preserves_financial(tmp_path, monkeypatch):
    import database
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(database, "DB_PATH", db_path)
    with database.get_db() as conn:
        conn.executescript(
            "CREATE TABLE bot_users(telegram_id INT PRIMARY KEY,is_blocked INT,"
            "registration_status TEXT,origin_bot_id INT,assigned_rep_id INT,"
            "referred_by_user_id INT,referred_by_code TEXT);"
            "CREATE TABLE removed_memberships(telegram_id INT PRIMARY KEY,is_blocked INT,"
            "registration_status TEXT,origin_bot_id INT,assigned_rep_id INT,"
            "referred_by_user_id INT,referred_by_code TEXT);"
            "CREATE TABLE accounts(id INT PRIMARY KEY,owner_tg_id INT,enable INT,"
            "deleted_at INT,sub_id TEXT,updated_at TEXT);"
            "CREATE TABLE financial_ledger(id INT PRIMARY KEY,user_id INT,amount INT);"
            "INSERT INTO bot_users VALUES(42,0,'approved',100,NULL,NULL,NULL);"
            "INSERT INTO accounts VALUES(5,42,1,NULL,'subsecret',NULL);"
            "INSERT INTO financial_ledger VALUES(1,42,-1000);")
    report = database.delete_bot_user_report(42)
    assert report["deleted"] and report["quarantined_accounts"] == 1
    with database.get_db() as conn:
        account = conn.execute("SELECT owner_tg_id,enable,deleted_at,sub_id "
                               "FROM accounts WHERE id=5").fetchone()
        assert account[0] is None and account[1] == 0
        assert account[2] is not None and account[3] is None
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0] == 0


# --- SVC-44/25/26: readiness genuine contracts ----------------------------------
def test_contract_evidence_requires_own_unskipped_testcases(tmp_path):
    import readiness_evidence
    xml = ('<testsuites><testsuite>'
           '<testcase classname="tests.test_v52_gateway_http" name="test_ok"/>'
           '<testcase classname="tests.test_v52_support" name="test_skip">'
           '<skipped/></testcase>'
           '</testsuite></testsuites>')
    report = tmp_path / "junit.xml"
    report.write_text(xml)
    digest = hashlib.sha256(xml.encode()).hexdigest()
    manifest = {"commit": "a" * 40, "evidence": {},
                "contracts": {
                    "subgateway_contract": {"file": "junit.xml", "sha256": digest},
                    "support_contract": {"file": "junit.xml", "sha256": digest},
                    "finance_acceptance": {"file": "junit.xml", "sha256": digest}},
                "entrypoints": {"root_admin_home": True}}
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    result = readiness_evidence.load_readiness_evidence(str(manifest_path), "a" * 40)
    assert result["contracts"] == {"subgateway_contract": True}
    # Bare boolean entrypoint claims are unbound and never certify.
    assert result["entrypoints"] == {}
    assert result["errors"]["entrypoints"] == "entrypoint_evidence_unbound"


def test_readiness_entrypoint_gate_and_governance():
    import readiness_service
    blocked = readiness_service.check_feature_readiness(
        entrypoint_evidence={"root_admin_home": True})
    assert blocked["entrypoint_gate"]["status"] == "BLOCKED"
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["test_count_is_not_acceptance"] is True
    # Missing/empty evidence blocks; bare booleans block; only commit+artifact
    # bound testcase evidence passes.
    assert readiness_service.check_feature_readiness()["overall_status"] == "BLOCKED"
    assert readiness_service.check_feature_readiness(
        entrypoint_evidence={})["entrypoint_gate"]["status"] == "BLOCKED"
    bare = {item["id"]: True for item in readiness_service.ENTRYPOINT_SCENARIOS}
    assert readiness_service.check_feature_readiness(
        entrypoint_evidence=bare, entrypoint_commit="a" * 40
    )["entrypoint_gate"]["status"] == "BLOCKED"
    full = {item["id"]: {"verified": True, "commit": "a" * 40,
                         "sha256": "b" * 64, "testcase": "test_x"}
            for item in readiness_service.ENTRYPOINT_SCENARIOS}
    assert readiness_service.check_feature_readiness(
        entrypoint_evidence=full, entrypoint_commit="c" * 40
    )["entrypoint_gate"]["status"] == "BLOCKED"
    passed = readiness_service.check_feature_readiness(
        entrypoint_evidence=full, entrypoint_commit="a" * 40,
        unknown_operations=2, pending_outbox=1)
    assert passed["entrypoint_gate"]["status"] == "PASS"
    # Accepted-order reconciliation stays independent of intake/readiness gates.
    assert passed["reconciliation"]["resume_required"] is True
    assert passed["reconciliation"]["feature_flags_may_suppress_reconciliation"] is False
    assert readiness_service.governance_status("a" * 40, "b" * 40)["status"] == "STALE"
    assert readiness_service.governance_status("a" * 40, "a" * 40)["status"] == "PASS"


def test_requirements_have_compatible_caps():
    text = open(os.path.join(os.path.dirname(__file__), "..", "requirements.txt")).read()
    for line in text.splitlines():
        if line and not line.startswith("#"):
            assert "<" in line, line


def test_service_admission_requires_successful_worker_stage_and_exact_sender():
    import runtime_workers

    async def exercise():
        app = SimpleNamespace(bot=SimpleNamespace(id=9001), bot_data={})
        service_running = asyncio.Event()
        sender_running = asyncio.Event()
        fail_stage = asyncio.Event()
        service_failed = asyncio.Event()

        async def run_service():
            runtime_workers.stage_result("service", ok=True)
            runtime_workers.stage_result("digital", ok=True)
            service_running.set()
            await fail_stage.wait()
            runtime_workers.stage_result("service", ok=False)
            service_failed.set()
            await asyncio.Future()

        async def run_sender():
            runtime_workers.stage_result("service-notices", ok=True)
            runtime_workers.stage_result("digital-notices", ok=True)
            sender_running.set()
            await asyncio.Future()

        ctx = {"bot_id": 9001, "require_service_workers": True}
        runtime_workers.start(app, [("paid-fulfillment", run_service), ("order-notices", run_sender)],
                              stage_contract=True)
        try:
            with pytest.raises(ValueError):
                runtime_workers.require_service_admission(ctx, "vpn_buy")
            await asyncio.wait_for(asyncio.gather(service_running.wait(), sender_running.wait()), timeout=3)
            runtime_workers.require_service_admission(ctx, "vpn_buy")
            assert runtime_workers.digital_ready(9001)
            with pytest.raises(ValueError):
                runtime_workers.require_service_admission({**ctx, "bot_id": 9002}, "vpn_buy")
            fail_stage.set()
            await asyncio.wait_for(service_failed.wait(), timeout=3)
            with pytest.raises(ValueError):
                runtime_workers.require_service_admission(ctx, "vpn_renew")
            assert runtime_workers.digital_ready(9001)
        finally:
            await runtime_workers.stop(app)
        assert not runtime_workers.digital_ready(9001)

    asyncio.run(exercise())
