"""Standalone aiohttp read-only subscription HTTP endpoint; never starts bot workers."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Any

from aiohttp import web

import config
import database
from domain_service import DomainError, normalize_hostname
import gateway_service

_LOG = logging.getLogger("hstagentbot.subscription_gateway")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,64}$")


class _RateLimiter:
    def __init__(self, limit=None, window=None, *, ip_limit=None, profile_limit=None, max_keys=None):
        self.limit = config.SUB_GATEWAY_RATE_PAIR_LIMIT if limit is None else limit
        self.window = config.SUB_GATEWAY_RATE_WINDOW_SECONDS if window is None else window
        self.ip_limit = config.SUB_GATEWAY_RATE_IP_LIMIT if ip_limit is None else ip_limit
        self.profile_limit = config.SUB_GATEWAY_RATE_PROFILE_LIMIT if profile_limit is None else profile_limit
        self.max_keys = config.SUB_GATEWAY_RATE_MAX_KEYS if max_keys is None else max_keys
        self.events = {}

    def prune(self, now=None):
        stamp = time.monotonic() if now is None else now
        for key, queue in tuple(self.events.items()):
            while queue and queue[0] <= stamp - self.window:
                queue.popleft()
            if not queue:
                self.events.pop(key, None)

    def allow(self, ip, token_digest, now=None):
        stamp = time.monotonic() if now is None else float(now)
        self.prune(stamp)
        keys = (("pair", ip, token_digest), ("ip", ip), ("profile", token_digest))
        limits = (self.limit, self.ip_limit, self.profile_limit)
        missing = sum(key not in self.events for key in keys)
        if len(self.events) + missing > self.max_keys:
            return False
        if any(len(self.events.get(key, ())) >= limit for key, limit in zip(keys, limits)):
            return False
        for key in keys:
            self.events.setdefault(key, deque()).append(stamp)
        return True


async def _maintenance(app):
    async def sweep():
        while True:
            await asyncio.sleep(config.SUB_GATEWAY_MAINTENANCE_INTERVAL_SECONDS)
            gateway_service.prune_cache(app["config_cache"])
            app["rate_limiter"].prune()
    task = asyncio.create_task(sweep())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        app["config_cache"].clear()
        app["rate_limiter"].events.clear()
        flights = [task for key, task in tuple(gateway_service._FLIGHTS.items()) if key[1] == id(app["config_cache"])]
        for flight in flights:
            flight.cancel()
        await asyncio.gather(*flights, return_exceptions=True)


def _default_adapter_factory():
    """Build read-only adapters from the canonical DB registry; secrets stay encrypted at rest."""
    import requests
    from crypto_store import decrypt_secret
    from panel_adapters.factory import PanelAdapterFactory
    from panel_adapters.manual_pool import ManualPoolRepository

    def panel_loader(panel_id):
        with database.get_db() as conn:
            row = conn.execute("SELECT * FROM panels WHERE id=?", (int(panel_id),)).fetchone()
            return dict(row) if row else None

    def account_loader(account_id):
        with database.get_db() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id=?", (int(account_id),)).fetchone()
            return dict(row) if row else None

    def session_factory(_panel):
        session = requests.Session()
        session.trust_env = False
        session.verify = True
        return session

    def account_id_resolver(panel_id, email):
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT id FROM accounts WHERE panel_id=? AND email=? AND deleted_at IS NULL",
                (int(panel_id), str(email)),
            ).fetchone()
            return int(row["id"]) if row else None

    return PanelAdapterFactory(
        panel_loader=panel_loader,
        account_loader=account_loader,
        session_factory=session_factory,
        manual_repository=ManualPoolRepository(config.DB_PATH),
        decryptor=decrypt_secret,
        manual_decryptor=lambda cipher: decrypt_secret(cipher, "hstagent/columns/v1"),
        transaction_probe=lambda: False,
        account_id_resolver=account_id_resolver,
    )


def create_app(
    *, db_factory=None, adapter_factory=None, canonical_host: str | None = None,
    trusted_proxy_cidrs=None, rate_limit: int | None = None, max_body_bytes: int = 1024,
) -> web.Application:
    settings = config.read_v52_settings()
    app = web.Application(client_max_size=int(max_body_bytes))
    app["db_factory"] = db_factory or database.get_db
    app["adapter_factory"] = adapter_factory if adapter_factory is not None else _default_adapter_factory()
    app["canonical_host"] = canonical_host if canonical_host is not None else getattr(config, "SUB_DOMAIN", "")
    app["trusted_proxy_cidrs"] = tuple(settings.trusted_proxy_cidrs if trusted_proxy_cidrs is None else trusted_proxy_cidrs)
    app["rate_limiter"] = _RateLimiter(rate_limit)
    app["max_body_bytes"] = int(max_body_bytes)
    app["config_cache"] = {}
    app.cleanup_ctx.append(_maintenance)
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/readyz", handle_ready)
    app.router.add_get("/s/{token}", handle_subscription)
    return app


async def handle_health(request: web.Request) -> web.Response:
    """Listener liveness only; no token, DB content or config is exposed."""
    return web.json_response({"status": "ok", "service": "subscription-gateway",
                              "independent_of_polling": True},
                             headers={"Cache-Control": "no-store"})


async def handle_ready(request: web.Request) -> web.Response:
    """Check local configuration and the schema needed to serve a request."""
    headers = {"Cache-Control": "no-store"}
    reason = None
    try:
        normalize_hostname(request.app["canonical_host"])
    except DomainError:
        reason = "canonical_host_invalid"
    if reason is None:
        try:
            with _connection(request.app["db_factory"]) as conn:
                conn.execute(
                    "SELECT p.token_hash,p.enabled,p.deleted_at,p.owner_tg_id,m.sort_order,"
                    "m.added_at,a.panel_id,a.credential_revision,d.hostname,d.status "
                    "FROM subscription_profiles p "
                    "JOIN subscription_profile_accounts m ON m.profile_id=p.profile_id "
                    "JOIN accounts a ON a.id=m.account_id CROSS JOIN sub_domains d LIMIT 0"
                )
        except Exception:
            reason = "subscription_schema_unavailable"
    if reason is not None:
        return web.json_response({"status": "not_ready", "reason": reason}, status=503,
                                 headers={**headers, "Retry-After": "30"})
    return web.json_response({"status": "ready", "service": "subscription-gateway"},
                             headers=headers)

def _remote_ip(request: web.Request) -> str:
    remote = request.remote or ""
    try:
        return str(ipaddress.ip_address(remote))
    except ValueError:
        return "unknown"


@contextmanager
def _connection(factory):
    value = factory()
    if hasattr(value, "__enter__"):
        with value as conn:
            yield conn
    else:
        try:
            yield value
        finally:
            close = getattr(value, "close", None)
            if callable(close):
                close()


async def handle_subscription(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "")
    no_store = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if not _TOKEN_RE.fullmatch(token):
        return web.Response(status=404, body=b"", headers=no_store, content_type="text/plain", charset="utf-8")
    if request.content_length is not None and request.content_length > request.app["max_body_bytes"]:
        return web.Response(status=400, body=b"", headers=no_store, content_type="text/plain", charset="utf-8")
    selected_format = request.query.get("format", "base64")
    if selected_format not in {"raw", "base64"}:
        return web.Response(status=400, body=b"", headers=no_store, content_type="text/plain", charset="utf-8")
    ip = _remote_ip(request)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    if not request.app["rate_limiter"].allow(ip, digest):
        return web.Response(status=429, body=b"", headers={**no_store, "Retry-After": str(request.app["rate_limiter"].window)},
                            content_type="text/plain", charset="utf-8")
    forwarded = request.headers.get("X-Forwarded-Host")
    try:
        with _connection(request.app["db_factory"]) as conn:
            result = await gateway_service.resolve_subscription_request(
                conn, token, request.host,
                canonical_host=request.app["canonical_host"],
                forwarded_host=forwarded, remote_ip=ip,
                trusted_proxy_cidrs=request.app["trusted_proxy_cidrs"],
                adapter_factory=request.app["adapter_factory"],
                cache=request.app["config_cache"],
            )
    except Exception:
        _LOG.warning("subscription request failed status=503 outcome=internal_error")
        return web.Response(status=503, body=b"", headers=no_store, content_type="text/plain", charset="utf-8")
    if result.status != 200:
        no_store["X-Subscription-Status"] = result.outcome
        if result.status == 503:
            # Partial/total source failure: keep the client's previous list.
            no_store["Retry-After"] = "60"
        _LOG.info("subscription request status=%s outcome=%s failures=%d", result.status, result.outcome, result.failures)
        return web.Response(status=result.status, body=b"", headers=no_store,
                            content_type="text/plain", charset="utf-8")
    try:
        body = gateway_service.encode_subscription(result.body, selected_format)
    except ValueError:
        return web.Response(status=400, body=b"", headers=no_store, content_type="text/plain", charset="utf-8")
    _LOG.info("subscription request status=200 bytes=%d outcome=%s failures=%d", len(body), result.outcome, result.failures)
    no_store["X-Subscription-Status"] = result.outcome
    return web.Response(status=200, body=body, headers=no_store,
                        content_type="text/plain", charset="utf-8")


async def _serve() -> None:
    settings = config.gateway_listener()
    app = create_app(trusted_proxy_cidrs=settings.trusted_proxy_cidrs)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.sub_gateway_host, port=settings.sub_gateway_port)
    try:
        await site.start()
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def main() -> None:
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
