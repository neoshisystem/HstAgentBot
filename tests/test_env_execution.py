"""ENV decisions exercised at service, transport and lifecycle boundaries."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import config
import gateway_service as gateway
import sub_gateway
from test_v52_gateway_acl import _database, TOKEN, Node


@pytest.mark.parametrize("key", config.PERFORMANCE_SETTINGS)
@pytest.mark.parametrize("raw", [None, "", " ", "invalid", "NaN", "Inf", True, "-1", "99999999999999999999"])
def test_performance_contract(key, raw):
    default, low, high = config.PERFORMANCE_SETTINGS[key]
    if raw is None or raw in ("", " "):
        assert config.read_performance_settings({key:raw})[key] == default
    else:
        with pytest.raises(ValueError, match=key):
            config.read_performance_settings({key:raw})


@pytest.mark.parametrize("key", config.PERFORMANCE_SETTINGS)
def test_zero_contract(key):
    if key == "SUB_GATEWAY_CACHE_TTL_SECONDS":
        assert config.read_performance_settings({key:"0"})[key] == 0
    else:
        with pytest.raises(ValueError):
            config.read_performance_settings({key:"0"})


def test_limiter_independent_scopes_capacity_and_idle_expiry():
    limiter = sub_gateway._RateLimiter(limit=10, ip_limit=2, profile_limit=2, max_keys=8, window=3)
    assert limiter.allow("ip1","a",0)
    assert limiter.allow("ip1","b",0)
    assert not limiter.allow("ip1","c",0)
    assert limiter.allow("ip2","a",0)
    assert not limiter.allow("ip3","a",0)
    assert len(limiter.events) <= 8
    assert not limiter.allow("ip3","c",0)  # capacity cannot evict active counters
    limiter.prune(3)
    assert not limiter.events
    assert limiter.allow("ip3","c",3)


def test_post_read_revocation_prevents_payload():
    async def exercise():
        conn = _database()
        class Factory:
            def resolve_account_adapter(self, aid):
                class Adapter:
                    async def get_client_configs(self, email):
                        conn.execute("UPDATE account_access_grants SET revoked_at=1")
                        return [Node("vless://private")]
                return Adapter()
        result = await gateway.resolve_subscription_request(conn,TOKEN,"canonical.example",
                   canonical_host="canonical.example",adapter_factory=Factory(),cache={})
        assert result.status == 404 and not result.body
        conn.close()
    asyncio.run(exercise())


def test_singleflight_waiter_cancel_error_retry_and_cache_bound():
    async def exercise():
        conn = _database()
        account = conn.execute("SELECT * FROM accounts WHERE id=11").fetchone()
        cache, calls = {}, []
        started, release = asyncio.Event(), asyncio.Event()
        class Factory:
            def resolve_account_adapter(self, aid):
                class Adapter:
                    async def get_client_configs(self, email):
                        calls.append(email)
                        started.set()
                        await release.wait()
                        if len(calls)==1:
                            raise ValueError("synthetic")
                        return [Node("vless://ok")]
                return Adapter()
        factory=Factory()
        first=asyncio.create_task(gateway.collect_configs([account],factory,cache=cache))
        await started.wait()
        second=asyncio.create_task(gateway.collect_configs([account],factory,cache=cache))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == ([],1)
        await asyncio.sleep(0)
        assert await gateway.collect_configs([account],factory,cache=cache,max_entries=1)==(["vless://ok"],0)
        assert len(calls)==2 and len(cache)==1
        assert await gateway.collect_configs([account],factory,cache=cache)==(["vless://ok"],0)
        assert len(calls)==2
        gateway.prune_cache(cache,now=float("inf"))
        assert not cache
        await gateway.collect_configs([account],factory,cache=cache,cache_ttl=0)
        assert not cache
        conn.close()
    asyncio.run(exercise())


def test_deadline_includes_semaphore_wait_and_factory():
    async def exercise():
        conn=_database()
        accounts=conn.execute("SELECT * FROM accounts").fetchall()
        calls=[]
        class Factory:
            async def resolve_account_adapter(self, aid):
                calls.append(aid)
                await asyncio.sleep(1)
        result=await gateway.collect_configs(accounts,Factory(),timeout=.01,concurrency=1,cache={})
        assert result == ([],2)
        await asyncio.sleep(.01)
        assert len(calls)==1
        conn.close()
    asyncio.run(exercise())


def test_listener_settings_and_legacy_compatibility(monkeypatch):
    monkeypatch.setenv("SUB_GATEWAY_BIND","127.0.0.1:9091")
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS","127.0.0.1/32")
    monkeypatch.setenv("SUB_BIND_HOST","127.0.0.2")
    with pytest.warns(FutureWarning):
        settings=config.gateway_listener()
    assert (settings.sub_gateway_host,settings.sub_gateway_port)==("127.0.0.1",9091)
    monkeypatch.delenv("SUB_GATEWAY_BIND")
    with pytest.warns(FutureWarning):
        assert config.gateway_listener().sub_gateway_port==config.SUB_PORT


def test_app_idle_maintenance_and_shutdown(monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    async def exercise():
        monkeypatch.setattr(config, "SUB_GATEWAY_MAINTENANCE_INTERVAL_SECONDS", .01)
        app = sub_gateway.create_app(adapter_factory=object(), canonical_host="canonical.example")
        limiter = app["rate_limiter"]
        swept = asyncio.Event()

        async with TestClient(TestServer(app)):
            now = sub_gateway.time.monotonic()
            app["config_cache"]["expired"] = (now - 1, ())
            app["config_cache"]["fresh"] = (now + limiter.window, ())
            assert limiter.allow("fresh-ip", "fresh-hash", now)
            assert limiter.allow("old-ip", "old-hash", now - limiter.window - 1)
            prune = limiter.prune

            def record_sweep():
                prune()
                swept.set()

            monkeypatch.setattr(limiter, "prune", record_sweep)
            await asyncio.wait_for(swept.wait(), timeout=2)
            assert set(app["config_cache"]) == {"fresh"}
            assert set(limiter.events) == {
                ("pair", "fresh-ip", "fresh-hash"), ("ip", "fresh-ip"), ("profile", "fresh-hash"),
            }

        assert not app["config_cache"] and not limiter.events

    asyncio.run(exercise())

def test_http_deadline_and_factory_timeout(monkeypatch):
    from panel_adapters.read_deadline import deadline,remaining_timeout
    from panel_adapters.factory import PanelAdapterFactory
    import panel_adapters.factory as module
    import time
    captured={}
    monkeypatch.setattr(module,"XUIOpenAPIAdapter",lambda *a,**kw:captured.update(kw) or SimpleNamespace())
    monkeypatch.setattr(config,"PANEL_HTTP_TIMEOUT_SECONDS",7)
    f=PanelAdapterFactory(panel_loader=lambda i:{"id":i,"panel_type":"xui"},
             account_loader=lambda i:{"panel_id":1},session_factory=lambda p:object())
    f.get_adapter(1)
    assert captured["timeout"]==7
    marker=deadline.set(time.monotonic()+.1)
    try:
        assert 0 < remaining_timeout(7) <= .1
    finally:
        deadline.reset(marker)
    assert remaining_timeout(7)==7


def test_idna_controls():
    assert gateway.select_request_host("مثال.ir",None,None).startswith("xn--")
    for host in ("bad\u200dname.example","evil.example/path","[::1]"):
        with pytest.raises(ValueError):
            gateway.select_request_host(host,None,None)


def test_staging_batch_atomic_and_snapshot_same_predicate(db, monkeypatch, tmp_path):
    import sqlite3
    import database
    import backup
    import inventory_import_service as staging
    from test_session51_staging import make_stage, put_policy, NOW
    monkeypatch.setattr(config,"INVENTORY_STAGING_BATCH_SIZE",2)
    with database.get_db() as conn:
        put_policy(conn,"0")
        tokens=sorted(make_stage(conn,state="consumed")[0] for _ in range(5))
        kept=make_stage(conn,state="claimed")[0]
        snapshot=tmp_path/"copy.sqlite3"
    with database.get_db() as conn, sqlite3.connect(snapshot) as dst:
        conn.backup(dst)
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_batch BEFORE DELETE ON inventory_import_staging "
                     f"WHEN OLD.token='{tokens[1]}' "
                     "BEGIN SELECT RAISE(ABORT,'batch failure'); END")
        with pytest.raises(sqlite3.IntegrityError):
            staging.purge_expired(conn,now=NOW+200)
        assert conn.execute("SELECT COUNT(*) FROM inventory_import_staging").fetchone()[0]==6
        conn.execute("DROP TRIGGER fail_batch")
        assert staging.purge_expired(conn,now=NOW+200)==2
        assert staging.purge_expired(conn,now=NOW+200)==2
        assert staging.purge_expired(conn,now=NOW+200)==1
        assert conn.execute("SELECT token FROM inventory_import_staging").fetchone()[0]==kept
    # Freeze time so the snapshot uses the exact same eligible set.
    monkeypatch.setattr(staging.time,"time",lambda:NOW+200)
    assert backup._filter_inventory_staging(snapshot)==5
    with sqlite3.connect(snapshot) as conn:
        assert conn.execute("SELECT token FROM inventory_import_staging").fetchone()[0]==kept
        assert conn.execute("PRAGMA integrity_check").fetchone()[0]=="ok"


def test_worker_uses_current_db_watchdog_and_shared_scheduler(db, monkeypatch):
    import database
    import rep_bot
    import usage_monitor
    monkeypatch.setattr(rep_bot,"_watchdog_cycle",AsyncMock())
    monkeypatch.setattr(usage_monitor,"process_pending",lambda:None)
    seen=[]
    async def sleep(interval):
        seen.append(interval)
        raise asyncio.CancelledError
    monkeypatch.setattr(rep_bot.asyncio,"sleep",sleep)
    with database.get_db() as conn:
        conn.execute("UPDATE system_settings SET value='17' WHERE key='watchdog_interval_sec'")
    app=SimpleNamespace(bot_data={"scheduler":{}})
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rep_bot.watchdog_worker(app))
    assert seen==[17] and app.bot_data["scheduler"]["watchdog_interval_seconds"]==17


def test_forms_and_receipt_consumers_use_central_settings(db, monkeypatch):
    import database
    import confirmation_service
    import inventory_import_service
    import v52_router
    import receipt_file_evidence
    from test_callback_confirmations import ROOT, BOT
    monkeypatch.setattr(config,"ACTION_CONFIRMATION_TTL_SECONDS",23)
    monkeypatch.setattr(config,"FSM_TTL_SECONDS",24)
    monkeypatch.setattr(config,"INVENTORY_STAGING_PREVIEW_TTL_SECONDS",25)
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        result=confirmation_service.create_confirmation(conn,actor_tg_id=ROOT,bot_id=BOT,action="fixture",
                    target_type="fixture",target_id=1,expected_revision=1,payload={},now=100)
        assert result["expires_at"]==123
        staged=inventory_import_service.stage(conn,actor_tg_id=ROOT,bot_id=BOT,kind="digital_inventory",
                    target_id=1,items=["synthetic"],now=100)
        assert staged["expires_at"]==125
    assert v52_router.DraftFSM().ttl_seconds==24
    monkeypatch.setattr(receipt_file_evidence,"RECEIPT_FILE_MAX_BYTES",2)
    photo=SimpleNamespace(file_id="synthetic",file_size=3)
    bot=SimpleNamespace(get_file=AsyncMock())
    assert asyncio.run(receipt_file_evidence.fingerprint_photo(bot,photo)) is None
    bot.get_file.assert_not_called()


from test_callback_confirmations import db


def test_standalone_serve_passes_bind_and_proxies(monkeypatch):
    settings=SimpleNamespace(sub_gateway_host="127.0.0.2",sub_gateway_port=9191,trusted_proxy_cidrs=("10.0.0.0/8",))
    seen={}
    monkeypatch.setattr(config,"gateway_listener",lambda:settings)
    monkeypatch.setattr(sub_gateway,"create_app",lambda **kw:seen.update(kw) or object())
    runner=SimpleNamespace(setup=AsyncMock(),cleanup=AsyncMock())
    monkeypatch.setattr(sub_gateway.web,"AppRunner",lambda *a,**kw:runner)
    def site(r,**kw):
        seen.update(kw)
        return SimpleNamespace(start=AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(sub_gateway.web,"TCPSite",site)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sub_gateway._serve())
    assert (seen["host"],seen["port"])==("127.0.0.2",9191)
    assert seen["trusted_proxy_cidrs"]==("10.0.0.0/8",)


def test_factory_real_http_receives_remaining_read_timeout(monkeypatch):
    from panel_adapters.factory import PanelAdapterFactory
    from panel_adapters.read_deadline import deadline
    import time
    requests=[]
    class Session:
        async def request(self, method,url,**kwargs):
            requests.append(kwargs)
            return SimpleNamespace(status_code=200,json=lambda:{"success":True,"obj":[]},headers={})
    factory=PanelAdapterFactory(panel_loader=lambda i:{"id":i,"panel_type":"xui","raw_url":"https://panel.invalid",
                "auth_cipher":"synthetic"},account_loader=lambda i:{"panel_id":1},session_factory=lambda p:Session(),
                decryptor=lambda *a:"synthetic-token",transaction_probe=lambda:False,http_timeout=10)
    async def exercise():
        adapter=factory.get_adapter(1)
        marker=deadline.set(time.monotonic()+.2)
        try:
            await adapter._request("GET","inbounds/list")
        finally:
            deadline.reset(marker)
        assert 0 < requests[0]["timeout"]<=.2
        await adapter._request("GET","inbounds/list")
        assert requests[-1]["timeout"]==10
    asyncio.run(exercise())


@pytest.mark.parametrize("worker,setting",[
    ("inventory_staging_cleanup_worker","INVENTORY_STAGING_CLEANUP_INTERVAL_SECONDS"),
    ("operational_report_worker","WORKER_OPERATIONAL_REPORT_INTERVAL_SECONDS"),
    ("account_rotation_worker","WORKER_ROTATION_INTERVAL_SECONDS"),
    ("paid_renewal_worker","WORKER_FULFILLMENT_INTERVAL_SECONDS"),
    ("paid_renewal_notice_worker","WORKER_ORDER_NOTICE_INTERVAL_SECONDS"),
    ("backup_document_worker","WORKER_BACKUP_DELIVERY_INTERVAL_SECONDS"),
    ("receipt_notification_worker","WORKER_RECEIPT_NOTICE_INTERVAL_SECONDS"),
])
def test_actual_workers_use_configured_interval(monkeypatch, worker, setting):
    import rep_bot
    import runtime_workers
    import receipt_cards
    import backup_delivery
    import paid_renewal_delivery,goods_delivery,expiry_delivery,support_delivery
    async def thread(*a,**kw):
        return None
    monkeypatch.setattr(runtime_workers,"run_in_thread",thread)
    monkeypatch.setattr(rep_bot,"process_receipt_notification_outbox",AsyncMock(return_value={}))
    monkeypatch.setattr(receipt_cards,"refresh",AsyncMock())
    monkeypatch.setattr(backup_delivery,"process_backup_deliveries",AsyncMock())
    for module in (paid_renewal_delivery,goods_delivery,expiry_delivery,support_delivery):
        monkeypatch.setattr(module,"deliver_pending",AsyncMock())
    monkeypatch.setattr(config,setting,19)
    seen=[]
    async def sleep(interval):
        seen.append(interval)
        raise asyncio.CancelledError
    monkeypatch.setattr(rep_bot.asyncio,"sleep",sleep)
    application=SimpleNamespace(bot=object())
    needs_app=worker in ("paid_renewal_notice_worker","backup_document_worker","receipt_notification_worker")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(getattr(rep_bot,worker)(application) if needs_app else getattr(rep_bot,worker)())
    assert seen==[19]
