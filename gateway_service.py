"""ACL-first subscription resolution and deterministic, short-lived panel config cache."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

import config
import domain_service


@dataclass(frozen=True)
class GatewayResult:
    status: int
    body: bytes = b""
    profile_id: int | None = None
    failures: int = 0
    outcome: str = "unavailable"


_FLIGHTS = {}

_CONFIG_CACHE: dict[tuple[int, int, str], tuple[float, tuple[str, ...]]] = {}


def _host(value: str) -> str:
    if not isinstance(value, str) or not value or "," in value:
        raise ValueError("invalid host")
    if any(unicodedata.category(ch).startswith("C") for ch in value):
        raise ValueError("invalid IDNA host")
    value = value.strip()
    if "://" in value or "@" in value or "/" in value or "?" in value or "#" in value:
        raise ValueError("invalid host")
    # Host headers may contain a numeric port; the port is never used for routing.
    if value.startswith("["):
        raise ValueError("IP literals are not accepted")
    name = value.rsplit(":", 1)[0] if value.count(":") == 1 and value.rsplit(":", 1)[1].isdigit() else value
    return domain_service.normalize_hostname(name)


def select_request_host(
    host: str, forwarded_host: str | None, remote_ip: str | None,
    trusted_proxy_cidrs: Iterable[str] = (),
) -> str:
    """Only honor X-Forwarded-Host when the socket peer is in an explicit CIDR allowlist."""
    selected = host
    if forwarded_host:
        trusted = False
        try:
            peer = ipaddress.ip_address(remote_ip or "")
            trusted = any(peer in ipaddress.ip_network(item, strict=False) for item in trusted_proxy_cidrs)
        except ValueError:
            trusted = False
        if trusted:
            if "," in forwarded_host:
                raise ValueError("multiple forwarded hosts are not accepted")
            selected = forwarded_host
    return _host(selected)


def _can_view_account(conn, owner_tg_id: int, account) -> bool:
    if account["deleted_at"] is not None:
        return False
    if account["owner_tg_id"] is not None and int(account["owner_tg_id"]) == int(owner_tg_id):
        return True
    if account["rep_id"] is not None:
        seller = conn.execute(
            "SELECT 1 FROM representatives WHERE id=? AND telegram_id=? "
            "AND is_active=1 AND deleted_at IS NULL",
            (int(account["rep_id"]), int(owner_tg_id)),
        ).fetchone()
        if seller:
            return True
    grant = conn.execute(
        "SELECT 1 FROM account_access_grants WHERE account_id=? AND grantee_tg_id=? "
        "AND access_level IN ('viewer','manager') AND revoked_at IS NULL",
        (int(account["id"]), int(owner_tg_id)),
    ).fetchone()
    return grant is not None


def _cache_key(account) -> tuple[int, int, str]:
    panel_id = int(account["panel_id"])
    account_id = int(account["id"])
    revision = str(account["revision"]) if "revision" in account.keys() else ""
    if "credential_revision" in account.keys():
        revision += ":" + str(account["credential_revision"])
    return panel_id, account_id, revision


def invalidate_cache(account_id: int | None = None) -> None:
    if account_id is None:
        _CONFIG_CACHE.clear()
    else:
        for key in tuple(_CONFIG_CACHE):
            if key[1] == int(account_id):
                _CONFIG_CACHE.pop(key, None)


def prune_cache(cache=None, *, now=None):
    selected = _CONFIG_CACHE if cache is None else cache
    stamp = time.monotonic() if now is None else now
    for key, value in tuple(selected.items()):
        if value[0] <= stamp:
            selected.pop(key, None)


async def collect_configs(
    accounts: list[Any], adapter_factory: Any, *,
    timeout=None, cache_ttl=None, concurrency=None, cache=None, max_entries=None, conn=None,
) -> tuple[list[str], int]:
    """The deadline includes semaphore wait, adapter resolution and HTTP retries."""
    from panel_adapters.read_deadline import deadline

    timeout = config.SUB_GATEWAY_PANEL_TIMEOUT_SECONDS if timeout is None else timeout
    cache_ttl = config.SUB_GATEWAY_CACHE_TTL_SECONDS if cache_ttl is None else cache_ttl
    concurrency = config.SUB_GATEWAY_READ_CONCURRENCY if concurrency is None else concurrency
    max_entries = config.SUB_GATEWAY_CACHE_MAX_ENTRIES if max_entries is None else max_entries
    selected_cache = _CONFIG_CACHE if cache is None else cache
    prune_cache(selected_cache)
    semaphore = asyncio.Semaphore(max(1, min(int(concurrency), 32)))
    end = time.monotonic() + float(timeout)

    async def fetch(account, key):
        marker = deadline.set(end)
        try:
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + max(0, end-time.monotonic())):
                async with semaphore:
                    adapter = adapter_factory.resolve_account_adapter(int(account["id"]))
                    if asyncio.iscoroutine(adapter):
                        adapter = await adapter
                    configs = await adapter.get_client_configs(str(account["email"]))
                uris = [node.uri for node in configs or () if isinstance(getattr(node, "uri", None), str)
                        and node.uri and "\n" not in node.uri and "\r" not in node.uri]
                if conn is not None and uris:
                    from rotation_service import verify_rotated_links
                    verify_rotated_links(conn, account, uris)
                if cache_ttl > 0:
                    prune_cache(selected_cache)
                    while len(selected_cache) >= max_entries:
                        selected_cache.pop(next(iter(selected_cache)))
                    selected_cache[key] = (time.monotonic() + min(float(cache_ttl), 30), tuple(uris))
                return uris, False
        except Exception:
            return [], True
        finally:
            deadline.reset(marker)

    async def one(account):
        key = _cache_key(account)
        cached = selected_cache.get(key)
        if cache_ttl > 0 and cached and cached[0] > time.monotonic():
            return list(cached[1]), False
        flight_key = (id(asyncio.get_running_loop()), id(selected_cache), id(adapter_factory), key)
        task = _FLIGHTS.get(flight_key)
        if task is None:
            task = asyncio.create_task(fetch(account, key))
            _FLIGHTS[flight_key] = task
            def finished(completed):
                if _FLIGHTS.get(flight_key) is completed:
                    _FLIGHTS.pop(flight_key, None)
            task.add_done_callback(finished)
        try:
            async with asyncio.timeout(max(0, end-time.monotonic())):
                return await asyncio.shield(task)
        except TimeoutError:
            return [], True

    results = await asyncio.gather(*(one(account) for account in accounts))
    ordered, seen, failures = [], set(), 0
    for uris, failed in results:
        failures += int(failed)
        for uri in uris:
            if uri not in seen:
                seen.add(uri)
                ordered.append(uri)
    return ordered, failures


async def resolve_subscription_request(
    conn, token: str, host: str, *, canonical_host: str,
    forwarded_host: str | None = None, remote_ip: str | None = None,
    trusted_proxy_cidrs: Iterable[str] = (), adapter_factory: Any = None,
    cache: dict | None = None, timeout=None, cache_ttl=None, concurrency=None, max_entries=None,
) -> GatewayResult:
    """Validate routing and current per-account ACLs before any cache lookup or panel read."""
    try:
        selected_host = select_request_host(host, forwarded_host, remote_ip, trusted_proxy_cidrs)
        canonical = domain_service.normalize_hostname(canonical_host)
    except Exception:
        return GatewayResult(404)
    if selected_host != canonical and domain_service.active_domain_rep(conn, selected_host) is None:
        return GatewayResult(404)
    if not isinstance(token, str) or not 40 <= len(token) <= 64:
        return GatewayResult(404)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    profile = conn.execute(
        "SELECT * FROM subscription_profiles WHERE token_hash=? AND enabled=1 AND deleted_at IS NULL",
        (token_hash,),
    ).fetchone()
    if profile is None or not domain_service.resolve_profile_host(conn, profile, selected_host, canonical):
        return GatewayResult(404)
    accounts = conn.execute(
        "SELECT a.* FROM subscription_profile_accounts m "
        "JOIN accounts a ON a.id=m.account_id "
        "WHERE m.profile_id=? ORDER BY m.sort_order,m.added_at,m.account_id",
        (int(profile["profile_id"]),),
    ).fetchall()
    # Every current owner/representative/grant decision is checked for every request,
    # even when the panel config cache is warm.
    authorized = [account for account in accounts if _can_view_account(conn, int(profile["owner_tg_id"]), account)]
    if not authorized:
        return GatewayResult(200, b"", int(profile["profile_id"]), outcome="healthy_empty")
    if adapter_factory is None:
        return GatewayResult(503, profile_id=int(profile["profile_id"]), failures=len(authorized), outcome="all_sources_failed")
    uris, failures = await collect_configs(authorized, adapter_factory, conn=conn, cache=cache, timeout=timeout,
                                           cache_ttl=cache_ttl, concurrency=concurrency, max_entries=max_entries)
    current = conn.execute("SELECT * FROM subscription_profiles WHERE profile_id=? AND enabled=1 AND deleted_at IS NULL",
                           (profile["profile_id"],)).fetchone()
    if (current is None or current["token_hash"] != token_hash
            or current["owner_tg_id"] != profile["owner_tg_id"]
            or not domain_service.resolve_profile_host(conn, current, selected_host, canonical)):
        return GatewayResult(404)
    for account in authorized:
        fresh = conn.execute("SELECT a.* FROM accounts a JOIN subscription_profile_accounts m ON m.account_id=a.id "
                             "WHERE a.id=? AND m.profile_id=?", (account["id"], profile["profile_id"])).fetchone()
        if (fresh is None or not _can_view_account(conn, int(current["owner_tg_id"]), fresh)
                or _cache_key(fresh) != _cache_key(account) or fresh["email"] != account["email"]):
            return GatewayResult(404)
    if failures:
        # CP0166 SVC-40 partial-failure contract: never return HTTP 200 with a
        # subset, because subscription clients replace their whole list with
        # the response. Any failed source makes the whole subscription a
        # retryable 503 with an empty body; the client keeps its previous
        # complete list and retries. Healthy-empty (no authorized accounts /
        # no configs and no failures) remains a genuine 200.
        return GatewayResult(503, b"", int(profile["profile_id"]), failures,
                             "partial_failure_retryable" if failures < len(authorized)
                             else "all_sources_failed")
    return GatewayResult(200, "\n".join(uris).encode("utf-8"),
                         int(profile["profile_id"]), 0,
                         "success" if uris else "healthy_empty")


def encode_subscription(uris_or_body: Iterable[str] | bytes, format_name: str) -> bytes:
    if format_name not in {"raw", "base64"}:
        raise ValueError("unsupported subscription format")
    if isinstance(uris_or_body, bytes):
        raw = uris_or_body
    else:
        raw = "\n".join(uris_or_body).encode("utf-8")
    return raw if format_name == "raw" else base64.b64encode(raw)


__all__ = ["GatewayResult", "select_request_host", "collect_configs",
           "resolve_subscription_request", "encode_subscription", "invalidate_cache"]
