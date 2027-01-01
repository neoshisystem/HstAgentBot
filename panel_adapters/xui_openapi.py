"""3X-UI central-client adapter. Network I/O is injected and always offline-testable."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import re
import time
from typing import Any, Callable, Mapping
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from .base import (
    AdapterUnavailable, BasePanelAdapter, CanonicalServerStatus, LookupResult,
    MutationResult, PanelCapabilities, ReconcileResult,
)
from .credentials import BEARER, PASSWORD, classify_panel_credential
from .models import (
    LEGACY_LIMITED_PANEL_VERSIONS, LEGACY_UPDATE, SUPPORTED_PANEL_VERSION, CanonicalClient, ClientCreateSpec, NodeConfig,
    expiry_seconds_to_panel_ms, normalize_expiry, normalize_volume,
    panel_version_support,
)
from .url_parser import parse_panel_url


@dataclass(frozen=True, slots=True)
class _HttpResult:
    status_code: int
    payload: Any = field(repr=False, compare=False)
    headers: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)


def _session_cookie_from(headers: Any) -> str | None:
    """Extract the panel session cookie pair from a login response.

    Only the ``name=value`` pair is returned; the remaining Set-Cookie
    attributes (Path, HttpOnly, ...) are dropped and the value is never logged.
    """
    if not headers:
        return None
    try:
        items = list(headers.items())
    except AttributeError:
        return None
    for name, value in items:
        if str(name).strip().lower() != "set-cookie" or not value:
            continue
        pair = str(value).split(";", 1)[0].strip()
        if "=" in pair and pair.split("=", 1)[1]:
            return pair
    return None


class XUIOpenAPIAdapter(BasePanelAdapter):
    """Client API adapter; it never logs raw responses, Bearer tokens or URIs.

    panel is the decoded panel row/mapping with raw_url and auth_cipher.
    The auth_cipher is opened with crypto_store's approved columns/v1 domain.
    transaction_probe, when supplied by the DB integration, must return True
    while a write transaction is active; requests are refused in that state.
    """

    ADAPTER_REVISION = "xui-openapi-v1"
    #: Bound upstream contract (SVC-41); see models.panel_version_support.
    SUPPORTED_PANEL_VERSION = SUPPORTED_PANEL_VERSION
    # Legacy replacement and invariant checks need every documented mutable
    # Client field from the read snapshot, including security and newer fields.
    # Read-only telemetry (traffic, created_at, updated_at, inboundIds) is not
    # part of the Client request schema and is intentionally excluded.
    _EDITABLE_FIELDS = frozenset({
        "email", "subId", "id", "uuid", "password", "auth", "flow",
        "totalGB", "expiryTime", "limitIp", "limitHwid", "tgId", "comment",
        "enable", "security", "secret", "adTag", "privateKey", "publicKey",
        "preSharedKey", "allowedIPs", "allowedIPsByInbound", "keepAlive",
        "group", "groupName", "reset", "resetDay", "resetWeekday", "resetMax",
        "autoRenew", "autoRenewInterval", "autoRenewOnDate",
        "clientHostRuleIds", "forwardedPorts", "reverse", "trafficReset",
        "trafficResetDay",
    })
    _REQUIRED_UPDATE_FIELDS = frozenset({
        "comment", "email", "enable", "expiryTime", "limitIp", "reset",
        "resetDay", "resetMax", "resetWeekday", "security", "subId", "tgId",
        "totalGB",
    })
    _CREDENTIAL_ALIASES = {"uuid": "id"}
    _CREDENTIAL_FIELDS = frozenset({
        "id", "uuid", "password", "auth", "flow", "secret", "adTag",
        "privateKey", "publicKey", "preSharedKey", "allowedIPs", "keepAlive",
    })
    _SUPPORTED_PROTOCOLS = frozenset({
        "vless", "vmess", "trojan", "ss", "shadowsocks", "hysteria", "hy2",
    })

    def __init__(
        self,
        panel: Mapping[str, Any],
        session: Any,
        *,
        timeout: float | tuple[float, float] = 10.0,
        decryptor: Callable[[str, str], str] | None = None,
        transaction_probe: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.time,
        account_id_resolver: Callable[[int, str], int | None] | None = None,
        operation_preflight: Callable[[str, Any, str], bool] | None = None,
    ):
        if not isinstance(panel, Mapping):
            raise TypeError("panel must be a mapping")
        if session is None or not callable(getattr(session, "request", None)):
            raise TypeError("an injected session with request() is required")
        if isinstance(timeout, (int, float)):
            if timeout <= 0:
                raise ValueError("timeout must be positive")
        elif (len(timeout) != 2 or any(float(item) <= 0 for item in timeout)):
            raise ValueError("timeout tuple must contain positive connect/read values")

        raw_url = panel.get("raw_url") or panel.get("base_url") or panel.get("url")
        self.endpoint = parse_panel_url(raw_url)
        cipher = panel.get("auth_cipher") or panel.get("api_token_cipher")
        if not isinstance(cipher, str) or not cipher:
            raise ValueError("panel credential is missing")
        if decryptor is None:
            from crypto_store import decrypt_secret
            decryptor = decrypt_secret
        try:
            secret = decryptor(cipher, "hstagent/columns/v1")
        except Exception:
            raise ValueError("panel credential could not be decrypted") from None
        if not isinstance(secret, str) or not secret.strip():
            raise ValueError("panel credential is invalid")

        declared = str(panel.get("auth_type") or "").strip().lower()
        credential = classify_panel_credential(secret)
        if declared in {BEARER, PASSWORD} and credential.kind != declared:
            # The stored secret no longer matches its declared scheme; the
            # column is authoritative, so refuse instead of guessing.
            raise ValueError("panel credential does not match its declared auth_type")
        self._auth_type = credential.kind
        self._bearer = credential.secret if credential.is_bearer else ""
        self._username = credential.username
        self._password = credential.password
        self._session_cookie: str | None = None
        self._login_lock = asyncio.Lock()

        self.panel_id = int(panel.get("id") or panel.get("panel_id") or 0)
        if self.panel_id <= 0:
            raise ValueError("panel id must be a positive integer")
        self._account_id_resolver = account_id_resolver
        self._operation_preflight = operation_preflight
        self._session = session
        self._timeout = timeout
        self._transaction_probe = transaction_probe
        self._clock = clock

        verified = {
            "verify_connection", "get_client", "list_clients", "get_client_configs",
            "rotate_subscription_url", "rotate_connection_credentials",
            "set_client_enabled", "set_traffic", "set_expiry", "extend_client", "get_inbound_traffic",
            "add_traffic_and_days",
        }
        if operation_preflight is not None:
            verified.add("create_client")
        # EV-03 is deliberately absent until the installed panel/Xray build has
        # demonstrated termination of existing live sessions.
        super().__init__(PanelCapabilities(frozenset(verified)))

    def __repr__(self) -> str:
        return (
            f"XUIOpenAPIAdapter(panel_id={self.panel_id!r}, "
            f"endpoint={self.endpoint.normalized_url!r}, auth_type={self._auth_type!r}, "
            f"credential=<redacted>, "
            f"capabilities={self.capabilities.methods!r})"
        )

    def _auth_headers(self) -> dict[str, str]:
        """Return the auth header for the stored scheme; never guess one."""
        if self._auth_type == PASSWORD:
            if not self._session_cookie:
                raise AdapterUnavailable("panel session cookie is not established")
            return {"Cookie": self._session_cookie}
        return {"Authorization": f"Bearer {self._bearer}"}

    async def _login(self, *, force: bool = False, stale_cookie: str | None = None) -> None:
        """Exchange ``username:password`` for a panel session cookie.

        Login is serialized so concurrent requests share one handshake
        (SVC-54).  ``force`` re-logs-in after an auth failure even when a
        (stale) cookie is cached.  A panel demanding a two-factor code is
        an explicit, actionable failure, never a silent retry loop.
        """
        if self._auth_type != PASSWORD:
            return
        if self._session_cookie and not force:
            return
        async with self._login_lock:
            if self._session_cookie and not force:
                return
            if force and stale_cookie is not None and self._session_cookie not in (None, stale_cookie):
                return  # a concurrent refresh already installed a fresh cookie
            if force:
                self._session_cookie = None
            result = await self._send(
                "POST", f"{self.endpoint.normalized_url}/login",
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json_body={"username": self._username, "password": self._password},
            )
            payload = result.payload if isinstance(result.payload, Mapping) else {}
            if not 200 <= result.status_code < 300 or payload.get("success") is not True:
                message = str(payload.get("msg") or "").lower()
                if any(marker in message for marker in
                       ("two", "2fa", "totp", "otp", "verification code")):
                    raise AdapterUnavailable(
                        "panel login requires a two-factor code (2FA), which password "
                        "auth does not support; use a Bearer API token for this panel")
                raise AdapterUnavailable("panel login was rejected")
            cookie = _session_cookie_from(result.headers)
            if not cookie:
                raise AdapterUnavailable("panel login returned no session cookie")
            self._session_cookie = cookie

    async def _send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> _HttpResult:
        """Send exactly one request, with TLS and redirects fail-closed."""
        if self._transaction_probe is None:
            raise AdapterUnavailable("transaction-state probe is required before panel I/O")
        try:
            in_transaction = bool(self._transaction_probe())
        except Exception:
            raise AdapterUnavailable("database transaction state is unavailable") from None
        if in_transaction:
            raise AdapterUnavailable("panel I/O refused while a DB transaction is active")
        from .read_deadline import remaining_timeout

        kwargs = {
            "headers": dict(headers),
            "timeout": remaining_timeout(self._timeout),
            "allow_redirects": False,
            "verify": True,
        }
        if params is not None:
            kwargs["params"] = dict(params)
        if json_body is not None:
            kwargs["json"] = json_body
        request = self._session.request
        try:
            if inspect.iscoroutinefunction(request):
                response = await request(method.upper(), url, **kwargs)
            else:
                response = await asyncio.to_thread(request, method.upper(), url, **kwargs)
                if inspect.isawaitable(response):
                    response = await response
            status = int(getattr(response, "status_code"))
            try:
                payload = response.json()
            except Exception:
                payload = None
            return _HttpResult(status, payload, getattr(response, "headers", None) or {})
        except AdapterUnavailable:
            raise
        except Exception:
            # Do not chain the raw exception: request exceptions can contain URL,
            # headers or other credentials depending on the HTTP implementation.
            raise AdapterUnavailable("panel transport failed or timed out") from None

    @staticmethod
    def _is_auth_failure(result: _HttpResult) -> bool:
        if result.status_code in (401, 403):
            return True
        payload = result.payload
        if isinstance(payload, Mapping) and payload.get("success") is False:
            message = str(payload.get("msg") or "").lower()
            return any(marker in message for marker in (
                "unauthorized", "unauthenticated", "not logged in",
                "session expired", "login required", "invalid session"))
        return False

    async def _request(
        self,
        method: str,
        api_path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> _HttpResult:
        """Send one authenticated API request; refresh a stale session safely.

        On an auth failure with password auth the cached cookie is dropped
        and one re-login happens.  The request itself is retried exactly
        once only for safe methods (GET/HEAD): a mutation whose outcome is
        uncertain is never blindly resent (SVC-54) — its auth-failure
        response is returned for the caller to classify as UNKNOWN, and the
        next call starts from the refreshed session.
        """
        if not isinstance(api_path, str) or not api_path or api_path.startswith("/"):
            raise ValueError("API path must be relative to panel API base")
        if "?" in api_path or "#" in api_path or ".." in api_path.split("/"):
            raise ValueError("API path is invalid")
        if self._auth_type == PASSWORD:
            await self._login()
        cookie_used = self._session_cookie
        headers = {"Accept": "application/json", **self._auth_headers()}
        result = await self._send(method, self.endpoint.url_for(api_path), headers=headers,
                                  params=params, json_body=json_body)
        if self._auth_type != PASSWORD or not self._is_auth_failure(result):
            return result
        # Only clear the cookie this request actually used; a concurrent
        # refresh may already have installed a fresh one.
        if self._session_cookie == cookie_used:
            await self._login(force=True, stale_cookie=cookie_used)
        if method.upper() not in {"GET", "HEAD"}:
            return result
        headers = {"Accept": "application/json", **self._auth_headers()}
        return await self._send(method, self.endpoint.url_for(api_path), headers=headers,
                                params=params, json_body=json_body)

    @staticmethod
    def _api_ok(result: _HttpResult) -> bool:
        return (
            200 <= result.status_code < 300
            and isinstance(result.payload, Mapping)
            and result.payload.get("success") is True
        )

    @staticmethod
    def _node_apply_unverified(result: _HttpResult, expected_node_ids=None) -> bool:
        """A successful master HTTP response is not proof of node application.

        3X-UI v3.13.0 reports applied/pending/failed with optional node and
        deletion outcomes; when no node is involved the fields are omitted,
        so absence alone never proves multi-node coverage.  When
        ``expected_node_ids`` is known (from the target inbounds' nodeId
        metadata), every expected node must report ``applied`` exactly.
        Older responses without these fields retain the read-back contract
        for independent panels.  Never expose raw node reasons.
        """
        obj = result.payload.get("obj") if isinstance(result.payload, Mapping) else None
        expected = {int(n) for n in (expected_node_ids or ())
                    if type(n) is int and n > 0}
        if not isinstance(obj, Mapping):
            return bool(expected)
        if "nodePending" in obj and obj["nodePending"] is not False:
            return True
        if "nodeResults" in obj:
            nodes = obj["nodeResults"]
            if not isinstance(nodes, list):
                return True
            seen_node_ids: set[int] = set()
            for node in nodes:
                if not isinstance(node, Mapping):
                    return True
                node_id = node.get("nodeId")
                if (type(node_id) is not int or node_id <= 0 or node_id in seen_node_ids
                        or node.get("status") != "applied"):
                    return True
                seen_node_ids.add(node_id)
            if expected and seen_node_ids != expected:
                return True
        elif expected:
            return True
        if "deleteOutcome" in obj and obj["deleteOutcome"] not in ("applied", "verified_absent"):
            return True
        if obj.get("deletePendingReason"):
            return True
        return False

    @staticmethod
    def _explicit_failure(result: _HttpResult) -> bool:
        # A client update may have already applied to some inbounds before
        # returning 4xx/success:false. Never classify that response as proven
        # total failure.
        return False

    @staticmethod
    def _obj(result: _HttpResult) -> Any:
        if not XUIOpenAPIAdapter._api_ok(result):
            raise AdapterUnavailable("panel returned a non-success or malformed response")
        return result.payload.get("obj")

    @staticmethod
    def _ms_to_seconds(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None
        return value // 1000

    @staticmethod
    def _connection_id(wire: Mapping[str, Any], *, record: bool) -> str | None:
        """The normalized API has a numeric row ID; inbound settings do not."""
        if "id" in wire and record and type(wire["id"]) is int:
            if wire["id"] <= 0:
                return None
            value = wire.get("uuid")
            try:
                UUID(value)
            except (TypeError, ValueError, AttributeError):
                return None
            return value
        aliases = [wire[key] for key in ("id", "uuid") if key in wire]
        if (not aliases or any(not isinstance(value, str) or not value.strip() for value in aliases)
                or any(value != aliases[0] for value in aliases)):
            return None
        return aliases[0]

    @staticmethod
    def _credential_revision(wire: Mapping[str, Any]) -> str | None:
        fields = {
            key: wire[key] for key in sorted(XUIOpenAPIAdapter._CREDENTIAL_FIELDS)
            if key in wire
        }
        if "id" in fields or "uuid" in fields:
            connection_id = XUIOpenAPIAdapter._connection_id(wire, record=True)
            if connection_id is None:
                return None
            fields["id"] = connection_id
            fields.pop("uuid", None)
        if not fields:
            return None
        try:
            encoded = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        except (TypeError, ValueError):
            return None
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]

    def _canonical(self, wire: Mapping[str, Any], *, discovery: bool = False) -> CanonicalClient:
        """Normalize one panel client row into the canonical shape.

        ``discovery`` is set only by :meth:`list_clients`. An administrator who
        attaches an existing 3X-UI panel starts with an empty local ``accounts``
        table while the panel already carries hundreds of live clients, and the
        whole purpose of the panel-scoped sync is to INSERT those clients for the
        first time. A discovery read therefore emits the sentinel ``account_id``
        ``0`` ("not yet bound locally") instead of aborting the entire listing.
        Every single-record operation (``get_client``, ``renew_client``,
        ``set_client_enable``, ``set_traffic`` and the create read-backs) keeps
        the strict contract and still fails closed.
        """
        email = wire.get("email")
        if not isinstance(email, str) or not email:
            raise AdapterUnavailable("client response has no valid email")
        enabled = wire.get("enable") if isinstance(wire.get("enable"), bool) else None
        # The current 3x-ui Clients API defines totalGB as bytes and zero as
        # unlimited; that wire contract is normalized here, never in core.
        quota_mode, quota_bytes = normalize_volume(wire.get("totalGB"), zero_is_unlimited=True)
        expiry_raw = wire.get("expiryTime")
        time_mode, expires_at = normalize_expiry(expiry_raw, zero_is_unlimited=True)
        traffic = wire.get("traffic")
        used = None
        if isinstance(traffic, Mapping):
            up, down = traffic.get("up"), traffic.get("down")
            if (isinstance(up, int) and not isinstance(up, bool) and up >= 0
                    and isinstance(down, int) and not isinstance(down, bool) and down >= 0):
                used = up + down
        # The published Client schema has no firstConnectedAt field. Do not
        # turn undocumented keys or creation timestamps into a fake first-connect time.
        first = None
        # 3X-UI exposes lastOnline under traffic; retain root fallback for
        # older/alternate responses without inventing a timestamp.
        last_raw = traffic.get("lastOnline") if isinstance(traffic, Mapping) else None
        if last_raw is None:
            last_raw = wire.get("lastOnline")
        last = self._ms_to_seconds(last_raw)
        app = wire.get("clientApp") if isinstance(wire.get("clientApp"), str) else None
        sub_id = wire.get("subId") if isinstance(wire.get("subId"), str) else None
        if self._account_id_resolver is None:
            raise AdapterUnavailable("canonical account_id mapping is required")
        try:
            account_id = self._account_id_resolver(self.panel_id, email)
        except Exception:
            raise AdapterUnavailable("canonical account_id mapping failed") from None
        if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
            if not discovery:
                raise AdapterUnavailable("canonical account_id mapping is unavailable")
            # Discovery sentinel: the client exists on the panel but has no local
            # accounts row yet. _sync_panel_rows inserts it with an auto-assigned
            # id (NULL into an INTEGER PRIMARY KEY AUTOINCREMENT column).
            account_id = 0
        return CanonicalClient(
            ref=(account_id, self.panel_id, email),
            enabled=enabled,
            quota_mode=quota_mode,
            quota_bytes=quota_bytes,
            used_bytes=used,
            time_mode=time_mode,
            expires_at=expires_at,
            first_connected_at=first,
            last_connected_at=last,
            client_app=app,
            subscription_id=sub_id,
            credential_revision=self._credential_revision(wire),
            observed_at=int(self._clock()),
            adapter_revision=self.ADAPTER_REVISION,
            on_hold_expiry_ms=wire.get("expiryTime") if time_mode == "on_hold" else None,
        )

    # 3X-UI answers a missing record with HTTP 200 and a well-formed error
    # envelope, while a genuinely unknown route answers 404. Verified against a
    # live panel: ``inbounds/get/999999`` and ``clients/get/<unknown>`` both return
    # ``{"success": false, "msg": "Obtain (record not found)"}`` with status 200,
    # whereas ``totally/bogus/route`` returns 404.
    @staticmethod
    def _is_missing_record(result: "_HttpResult") -> bool:
        payload = result.payload
        return (result.status_code == 200 and isinstance(payload, Mapping)
                and payload.get("success") is False
                and payload.get("msg") == "Obtain (record not found)"
                and payload.get("obj") is None)

    async def _get_wire_client(self, email: str) -> tuple[str, Mapping[str, Any] | None, _HttpResult | None]:
        try:
            result = await self._request("GET", f"clients/get/{quote(email, safe='')}")
        except AdapterUnavailable:
            return "unavailable", None, None
        if result.status_code >= 500 or result.status_code < 200 or result.status_code >= 300:
            return "unavailable", None, result
        if not self._api_ok(result):
            if self._is_missing_record(result):
                return "not_found", None, result
            return "unavailable", None, result
        obj = result.payload.get("obj")
        # ``clients/get`` wraps the record: obj == {"client": {...}, "inboundIds": [...]}.
        # Unwrapping is mandatory — reading ``email`` straight off the envelope found
        # nothing and reported an existing client as unavailable. The envelope-level
        # ``inboundIds`` is read-only telemetry the read-back verification needs, so
        # it is carried onto the unwrapped mapping rather than lost.
        if isinstance(obj, Mapping) and isinstance(obj.get("client"), Mapping):
            envelope = obj
            obj = dict(envelope["client"])
            if "inboundIds" in envelope:
                if "inboundIds" in obj and obj["inboundIds"] != envelope["inboundIds"]:
                    return "unavailable", None, result
                obj["inboundIds"] = envelope["inboundIds"]
        if not isinstance(obj, Mapping) or obj.get("email") != email:
            return "unavailable", None, result
        return "found", obj, result

    async def verify_connection(self) -> CanonicalServerStatus:
        try:
            result = await self._request("GET", "server/status")
            obj = self._obj(result)
            if not isinstance(obj, Mapping):
                raise AdapterUnavailable("server status payload is malformed")
            cpu = obj.get("cpu")
            cpu_value = float(cpu) if isinstance(cpu, (int, float)) and not isinstance(cpu, bool) else None
            if cpu_value is not None and (cpu_value < 0 or cpu_value > 100):
                cpu_value = None
            mem = obj.get("mem") if isinstance(obj.get("mem"), Mapping) else {}
            ram_used = mem.get("current") if isinstance(mem.get("current"), int) and not isinstance(mem.get("current"), bool) and mem.get("current") >= 0 else None
            ram_total = mem.get("total") if isinstance(mem.get("total"), int) and not isinstance(mem.get("total"), bool) and mem.get("total") >= 0 else None
            xray = obj.get("xray") if isinstance(obj.get("xray"), Mapping) else {}
            state = xray.get("state")
            version = obj.get("panelVersion") if isinstance(obj.get("panelVersion"), str) else None
            policy = panel_version_support(version, multi_node=None)
            local_ids = None
            if policy["version"] in LEGACY_LIMITED_PANEL_VERSIONS:
                # v3.11.0 InboundOption omits nodeId for local inbounds.
                # server/status itself does not establish topology.
                options = self._obj(await self._request("GET", "inbounds/options"))
                if (isinstance(options, list) and options
                        and all(isinstance(r, Mapping) and type(r.get("id")) is int and r["id"] > 0
                                and (r.get("nodeId") is None or
                                     (type(r["nodeId"]) is int and r["nodeId"] > 0)) for r in options)
                        and len({r["id"] for r in options}) == len(options)):
                    remote = any(r.get("nodeId") or r.get("nodeAddress") for r in options)
                    policy = panel_version_support(version, multi_node=remote)
                    if not remote:
                        local_ids = frozenset(r["id"] for r in options)
            return CanonicalServerStatus(
                reachable=True,
                panel_version=version,
                version_support=policy["support"],
                update_contract=policy["contract"],
                independent_inbounds=local_ids,
                transport_security=self.endpoint.transport_security,
                core_running=(state == "running") if isinstance(state, str) else None,
                cpu_percent=cpu_value,
                ram_used_bytes=ram_used,
                ram_total_bytes=ram_total,
                observed_at=int(self._clock()),
            )
        except AdapterUnavailable:
            raise
        except Exception:
            raise AdapterUnavailable("server status could not be normalized") from None

    @staticmethod
    def _usage(traffic: Any) -> int | None:
        if not isinstance(traffic, Mapping):
            return None
        up, down = traffic.get("up"), traffic.get("down")
        if type(up) is not int or type(down) is not int or min(up, down) < 0:
            return None
        return up + down

    async def _read_live_traffic(self, identifier: str) -> Mapping[str, Any] | None:
        try:
            result = await self._request("GET", f"clients/traffic/{quote(identifier, safe='')}")
        except AdapterUnavailable:
            return None
        if not self._api_ok(result):
            return None
        traffic = result.payload.get("obj")
        if (self._usage(traffic) is not None
                and ("email" not in traffic or traffic["email"] == identifier)):
            return traffic
        return None

    async def _merge_live_traffic(self, wire: Mapping[str, Any], identifier: str, *,
                                  force: bool = False) -> Mapping[str, Any]:
        if not force and self._usage(wire.get("traffic")) is not None:
            return wire
        traffic = await self._read_live_traffic(identifier)
        return {**wire, "traffic": traffic}

    async def _get_live_wire_client(self, identifier: str, *, force_traffic: bool = False,
                                    traffic_first: bool = False):
        traffic = await self._read_live_traffic(identifier) if traffic_first else None
        state, wire, result = await self._get_wire_client(identifier)
        if state != "found":
            return state, wire, result
        if traffic_first:
            wire = {**wire, "traffic": traffic}
        else:
            wire = await self._merge_live_traffic(wire, identifier, force=force_traffic)
        if self._usage(wire.get("traffic")) is None or type(wire.get("enable")) is not bool:
            return "unavailable", None, result
        return state, wire, result

    @staticmethod
    def _matches_before(actual, expected):
        if expected is None:
            return True
        return all(
            (type(actual.used_bytes) is int and type(value) is int
             and actual.used_bytes >= value >= 0)
            if key == "used_bytes" else getattr(actual, key, None) == value
            for key, value in expected.items()
        )

    @staticmethod
    def _snapshot_inbounds(wire):
        ids = wire.get("inboundIds")
        if (not isinstance(ids, list) or not ids or len(ids) > 128
                or any(type(item) is not int or not 0 < item < 2**63 for item in ids)
                or len(set(ids)) != len(ids)):
            return None
        return sorted(ids)

    async def get_client(self, identifier: str) -> LookupResult:
        if not isinstance(identifier, str) or not identifier:
            return LookupResult("unavailable", evidence={"reason": "invalid_identifier"})
        state, wire, result = await self._get_wire_client(identifier)
        if state != "found":
            return LookupResult(state, evidence={"http_status": result.status_code if result else None})
        wire = await self._merge_live_traffic(wire, identifier)
        try:
            client = self._canonical(wire)
        except AdapterUnavailable:
            return LookupResult("unavailable", evidence={"reason": "malformed_client"})
        return LookupResult("found", client, {"http_status": 200, "panel_id": self.panel_id,
                                              "inbound_ids": self._snapshot_inbounds(wire)})

    async def list_clients(self, scope_filter: str | None = None) -> list[CanonicalClient]:
        try:
            result = await self._request("GET", "clients/list")
            obj = self._obj(result)
            if not isinstance(obj, list):
                raise AdapterUnavailable("clients/list returned a malformed collection")
            clients = [self._canonical(row, discovery=True) for row in obj if isinstance(row, Mapping)]
            if len(clients) != len(obj):
                raise AdapterUnavailable("clients/list contains malformed client rows")
            if scope_filter:
                clients = [c for c in clients if scope_filter.casefold() in c.ref[2].casefold()]
            return clients
        except AdapterUnavailable:
            raise
        except Exception:
            raise AdapterUnavailable("client list could not be normalized") from None

    async def probe_node_application(self, identifier: str) -> dict:
        """Read-only per-node application probe for UNKNOWN reconciliation.

        3x-ui v3.13.0 exposes ``nodeResults`` only on mutation responses;
        there is no per-client node-application GET. A master client/inbound
        read therefore can never prove ``applied``. This probe derives the
        expected node set from the client's current inboundIds and reports
        ``pending`` while the node is enabled/online with no config-dirty or
        last-error marker, otherwise ``unknown``. Callers keep the operation
        UNKNOWN/escalated; only a mutation ACK or operator decision with
        directional master read-back can close it. No mutation is sent.
        """
        if not isinstance(identifier, str) or not identifier:
            return {"node_results": [], "reason": "invalid_identifier"}
        state, wire, _result = await self._get_wire_client(identifier)
        if state != "found" or wire is None:
            return {"node_results": [], "reason": "client_" + state}
        inbound_ids = wire.get("inboundIds")
        if not isinstance(inbound_ids, list) or not inbound_ids or any(
                type(v) is not int or v <= 0 for v in inbound_ids):
            return {"node_results": [], "reason": "inbound_ids_unavailable"}
        inbounds = await self.list_inbounds()
        by_id = {row["id"]: row for row in inbounds}
        if any(v not in by_id for v in inbound_ids):
            return {"node_results": [], "reason": "inbound_mapping_incomplete"}
        node_ids = sorted({by_id[v]["node_id"] for v in inbound_ids
                           if type(by_id[v].get("node_id")) is int and by_id[v]["node_id"] > 0})
        if not node_ids:
            return {"node_results": [], "reason": "no_remote_nodes"}
        try:
            result = await self._request("GET", "nodes/list")
            rows = self._obj(result)
        except Exception:
            rows = None
        health = {}
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, Mapping) and type(row.get("id")) is int:
                    health[row["id"]] = row
        results = []
        for node_id in node_ids:
            row = health.get(node_id)
            clean = bool(row) and row.get("enable") is not False and str(row.get("status") or "").lower() == "online" and not row.get("configDirty") and not str(row.get("lastError") or "").strip()
            results.append({"node_id": node_id,
                            "status": "pending" if clean else "unknown",
                            "reason": "node_application_unverified_by_master_read" if clean else "node_health_unverified"})
        return {"node_results": results, "reason": "master_read_cannot_prove_node_application"}

    async def get_client_configs(self, identifier: str) -> list[NodeConfig]:
        try:
            result = await self._request("GET", f"clients/links/{quote(identifier, safe='')}")
            obj = self._obj(result)
            if not isinstance(obj, list):
                raise AdapterUnavailable("clients/links returned a malformed collection")
            configs: list[NodeConfig] = []
            for index, raw_uri in enumerate(obj):
                if not isinstance(raw_uri, str):
                    raise AdapterUnavailable("client config entry is malformed")
                parsed = urlsplit(raw_uri)
                protocol = parsed.scheme.lower()
                if protocol not in self._SUPPORTED_PROTOCOLS:
                    raise AdapterUnavailable("panel returned an unsupported config protocol")
                label = unquote(parsed.fragment) if parsed.fragment else f"{protocol}-{index + 1}"
                node_key = hashlib.sha256(raw_uri.encode("utf-8")).hexdigest()[:16]
                configs.append(NodeConfig(node_key, label, protocol, raw_uri))
            return configs
        except AdapterUnavailable:
            raise
        except Exception:
            raise AdapterUnavailable("client configs could not be normalized") from None

    def _editable_payload(self, wire: Mapping[str, Any]) -> dict[str, Any]:
        payload = {key: deepcopy(wire[key]) for key in self._EDITABLE_FIELDS if key in wire}
        # The central API response may expose uuid; its update input is id.
        if "id" in wire or "uuid" in wire:
            connection_id = self._connection_id(wire, record=True)
            if connection_id is None:
                raise AdapterUnavailable("client snapshot has ambiguous connection identity")
            payload["id"] = connection_id
        payload.pop("uuid", None)
        missing = sorted(self._REQUIRED_UPDATE_FIELDS - payload.keys())
        if missing:
            raise AdapterUnavailable("client snapshot lacks required update fields: " + ",".join(missing))
        if not isinstance(payload.get("email"), str):
            raise AdapterUnavailable("client snapshot lacks email")
        return payload

    @staticmethod
    def _update_failure_state(result: _HttpResult) -> str:
        # clients/update and bulkAdjust can affect several inbounds. The OpenAPI
        # contract explicitly allows partial application even with success:false
        # or a 4xx response, so no such response is a proven total failure.
        return "unknown"

    async def _post_full_client(self, email: str, payload: dict[str, Any]) -> _HttpResult:
        return await self._request("POST", f"clients/update/{quote(email, safe='')}", json_body=payload)

    @classmethod
    def _write_receipt(cls, sent, stage):
        # Never copy provider text, exception strings or credential material.
        info = {"stage": stage, "ack": cls._update_ack_kind(sent)}
        if 100 <= sent.status_code <= 599:
            info["http_status"] = sent.status_code
        if info["ack"] == "rejected_unspecified":
            msg = sent.payload["msg"][:2048].casefold()
            for marker, category in (("duplicate subid:", "duplicate_sub"),
                                     ("client subid contains an invalid character:", "invalid_sub"),
                                     ("cannot unmarshal", "invalid_json_type")):
                if marker in msg:
                    info["ack"] = category
                    break
        obj = sent.payload.get("obj") if isinstance(sent.payload, Mapping) else None
        if isinstance(obj, Mapping) and "nodeResults" in obj:
            from operation_service import sanitize_node_results
            nodes = sanitize_node_results(obj["nodeResults"])
            if nodes:
                # Keep the bounded journal independent of the provider's free text.
                info["node_results"] = nodes[:100]
                if len(nodes) > 100:
                    info["nodes_truncated"] = True
        if cls._node_apply_unverified(sent):
            info.update(reason="node_apply_unverified", node_apply_unverified=True)
        return info

    async def _rotation_write(self, email, wire, changes, preflight):
        status = await self._update_status()
        if isinstance(status, MutationResult):
            return status
        if failure := self._legacy_scope_failure(status, wire):
            return failure
        contract = status.update_contract
        # v3.13 client_partial_update.go preserves per-inbound flow only on omission.
        payload = dict(changes)
        if contract == LEGACY_UPDATE:
            payload = {**self._editable_payload(wire), **changes}
        if not preflight():
            return MutationResult("definite_failure", {"network_call_made": False})
        try:
            sent = await self._post_full_client(email, payload)
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "update", "ack": "transport_error",
                                              "contract": contract})
        info = self._write_receipt(sent, "update")
        info["contract"] = contract
        if not self._api_ok(sent) or info.get("node_apply_unverified"):
            return MutationResult("unknown", info)
        return info

    def _rotation_invariants(self, wire, fields):
        stable = self._editable_payload(wire)
        for field in fields:
            stable.pop(field, None)
        return hashlib.sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _rotation_bound(self, wire, changes, expected):
        if expected is None:
            return True
        current = wire.get("subId") if "subId" in changes else self._connection_id(wire, record=True)
        return (
            current == expected["prior"] and current not in changes.values()
            and self._snapshot_inbounds(wire) == expected.get("inbounds")
            and self._rotation_invariants(wire, changes) == expected.get("invariants")
        )

    async def rotate_subscription_url(self, identifier: str, candidate: str, operation_id: str, *, expected_scope=None) -> MutationResult:
        if not isinstance(candidate, str) or not candidate or not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_candidate_or_operation"})
        if self._operation_preflight is None:
            return MutationResult("definite_failure", {"reason": "encrypted_candidate_preflight_not_configured", "network_call_made": False})
        try:
            prepared = bool(self._operation_preflight(operation_id, candidate, "subscription_id"))
        except Exception:
            prepared = False
        if not prepared:
            return MutationResult("definite_failure", {"reason": "encrypted_candidate_not_confirmed", "network_call_made": False})
        state, wire, _ = await self._get_live_wire_client(identifier)
        if state != "found":
            return MutationResult("unknown", {"stage": "pre_read", "lookup": state})
        try:
            old = self._canonical(wire)
            changes = {"subId": candidate}
            if not self._rotation_bound(wire, changes, expected_scope):
                return MutationResult("definite_failure", {"network_call_made": False, "stage": "scope"})
            info = await self._rotation_write(
                identifier, wire, changes,
                lambda: self._operation_preflight(operation_id, candidate, "subscription_id"))
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "write_or_preflight"})
        if isinstance(info, MutationResult):
            return info
        new_state, new_wire, read = await self._get_live_wire_client(identifier)
        if read:
            info["read_status"] = read.status_code
        if new_state != "found" or new_wire is None:
            return MutationResult("unknown", {**info, "stage": "readback", "lookup": new_state})
        try:
            current = self._canonical(new_wire)
            unchanged = self._rotation_invariants(wire, changes) == self._rotation_invariants(new_wire, changes)
        except AdapterUnavailable:
            return MutationResult("unknown", {**info, "stage": "readback_malformed"})
        matches = (
            current.subscription_id == candidate and unchanged and current.ref == old.ref
            and self._snapshot_inbounds(wire) is not None
            and self._snapshot_inbounds(wire) == self._snapshot_inbounds(new_wire)
            and current.enabled == old.enabled
            and current.quota_mode == old.quota_mode
            and current.quota_bytes == old.quota_bytes
            and current.time_mode == old.time_mode
            and current.expires_at == old.expires_at
            and type(current.used_bytes) is int and type(old.used_bytes) is int and current.used_bytes >= old.used_bytes
        )
        return MutationResult(
            "success" if matches else "unknown",
            {**info, "stage": "readback", "matches": matches},
            {"subscription_id": "rotated", "enable_and_quota_preserved": matches},
        )

    def _normalize_credential_candidate(self, candidate: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(candidate, Mapping) or not candidate:
            raise ValueError("credential candidate must be a non-empty mapping")
        snapshot = deepcopy(dict(candidate))
        normalized: dict[str, Any] = {}
        for key, value in snapshot.items():
            if key not in self._CREDENTIAL_FIELDS:
                raise ValueError("credential candidate contains an unsupported field")
            target = self._CREDENTIAL_ALIASES.get(key, key)
            if target in normalized:
                raise ValueError("credential aliases collide")
            if not isinstance(value, (str, int, bool)) or value == "":
                raise ValueError("credential value is invalid")
            normalized[target] = value
        return normalized

    @staticmethod
    def _load_settings(inbound: Mapping[str, Any]) -> Mapping[str, Any] | None:
        settings = inbound.get("settings")
        if isinstance(settings, str):
            try:
                settings = json.loads(settings)
            except (TypeError, ValueError):
                return None
        return settings if isinstance(settings, Mapping) else None

    async def _verify_inbound_credentials(
        self, email: str, inbound_ids: list[int], candidate: Mapping[str, Any],
        *, uuid_protocols_only: bool = False,
    ) -> bool:
        if not inbound_ids:
            return False
        try:
            result = await self._request("GET", "inbounds/list")
            rows = self._obj(result)
        except AdapterUnavailable:
            return False
        if not isinstance(rows, list):
            return False
        by_id = {row.get("id"): row for row in rows if isinstance(row, Mapping) and type(row.get("id")) is int}
        if any(sum(1 for row in rows if isinstance(row, Mapping)
                   and type(row.get("id")) is int and row["id"] == inbound_id) != 1
               for inbound_id in inbound_ids):
            return False
        for inbound_id in inbound_ids:
            inbound = by_id[inbound_id]
            if uuid_protocols_only and inbound.get("protocol") not in {"vless", "vmess"}:
                return False
            settings = self._load_settings(inbound)
            clients = settings.get("clients") if settings else None
            if not isinstance(clients, list):
                return False
            matched = [c for c in clients if isinstance(c, Mapping) and c.get("email") == email]
            if len(matched) != 1:
                return False
            client = matched[0]
            for field_name, expected in candidate.items():
                observed = (self._connection_id(client, record=False) if field_name == "id"
                            else client.get(field_name))
                if observed != expected:
                    return False
        return True

    async def read_rotation_snapshot(self, identifier: str, kind: str):
        """Read the current effect and an invariant digest for independent recovery."""
        state, wire, _ = await self._get_live_wire_client(identifier)
        if state != "found" or wire is None:
            return None
        client = self._canonical(wire)
        if client.enabled is None or client.quota_mode == "unknown" or client.time_mode == "unknown":
            return None
        inbounds = wire.get("inboundIds")
        if (not isinstance(inbounds, list) or not inbounds
                or any(type(item) is not int or item <= 0 for item in inbounds)
                or len(set(inbounds)) != len(inbounds)):
            return None
        if kind == "sub":
            current = wire.get("subId")
            if not isinstance(current, str) or not current:
                return None
        elif kind == "cred":
            current = self._connection_id(wire, record=True)
            try:
                UUID(current)
            except (TypeError, ValueError, AttributeError):
                return None
            if not await self._verify_inbound_credentials(
                identifier, inbounds, {"id": current}, uuid_protocols_only=True,
            ):
                return None
        else:
            return None
        field = "subId" if kind == "sub" else "id"
        digest = self._rotation_invariants(wire, (field,))
        # Distinguish concurrent administrative edits from changed access.
        # Keep the old full digest for operations prepared before this version.
        access = self._rotation_invariants(wire, (field, "comment", "group", "groupName", "tgId"))
        return {"ref": list(client.ref), "inbounds": sorted(inbounds),
                "invariants": digest, "access_digest": access}, current

    async def rotate_connection_credentials(
        self, identifier: str, candidate: dict, operation_id: str,
        *, require_uuid_inbounds: bool = False, expected_scope=None,
    ) -> MutationResult:
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        try:
            # Freeze the exact candidate once, before persistence and network.
            stable_candidate = self._normalize_credential_candidate(candidate)
        except (TypeError, ValueError):
            return MutationResult("definite_failure", {"reason": "invalid_credential_candidate"})
        if self._operation_preflight is None:
            return MutationResult("definite_failure", {"reason": "encrypted_candidate_preflight_not_configured", "network_call_made": False})
        try:
            prepared = bool(self._operation_preflight(operation_id, stable_candidate, "connection_credentials"))
        except Exception:
            prepared = False
        if not prepared:
            return MutationResult("definite_failure", {"reason": "encrypted_candidate_not_confirmed", "network_call_made": False})
        state, wire, _ = await self._get_live_wire_client(identifier)
        if state != "found" or wire is None:
            return MutationResult("unknown", {"stage": "pre_read", "lookup": state})
        inbound_ids = wire.get("inboundIds")
        if (not isinstance(inbound_ids, list) or not inbound_ids
                or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in inbound_ids)):
            return MutationResult("unknown", {"stage": "pre_read", "reason": "inbound_scope_unavailable"})
        if require_uuid_inbounds:
            current = self._connection_id(wire, record=True)
            if (set(stable_candidate) != {"id"} or not isinstance(current, str)
                    or not await self._verify_inbound_credentials(
                        identifier, inbound_ids, {"id": current}, uuid_protocols_only=True,
                    )):
                return MutationResult("definite_failure", {"network_call_made": False})
        try:
            changes = stable_candidate
            if not self._rotation_bound(wire, changes, expected_scope):
                return MutationResult("definite_failure", {"network_call_made": False, "stage": "scope"})
            info = await self._rotation_write(
                identifier, wire, changes,
                lambda: self._operation_preflight(operation_id, stable_candidate, "connection_credentials"))
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "write_or_preflight"})
        if isinstance(info, MutationResult):
            return info
        read_state, read_wire, read = await self._get_live_wire_client(identifier)
        if read:
            info["read_status"] = read.status_code
        if read_state != "found" or read_wire is None:
            return MutationResult("unknown", {**info, "stage": "client_readback", "lookup": read_state})
        central_match = all(
            (self._connection_id(read_wire, record=True) if field_name == "id"
             else read_wire.get(field_name)) == expected
            for field_name, expected in stable_candidate.items()
        )
        try:
            before_canonical = self._canonical(wire)
            after_canonical = self._canonical(read_wire)
            stable = self._rotation_invariants(wire, changes) == self._rotation_invariants(read_wire, changes)
        except AdapterUnavailable:
            return MutationResult("unknown", {**info, "stage": "client_readback_malformed"})
        same_inbounds = read_wire.get("inboundIds") == inbound_ids
        unrelated_preserved = (
            stable and after_canonical.ref == before_canonical.ref
            and after_canonical.enabled == before_canonical.enabled
            and after_canonical.subscription_id == before_canonical.subscription_id
            and after_canonical.quota_mode == before_canonical.quota_mode
            and after_canonical.quota_bytes == before_canonical.quota_bytes
            and after_canonical.time_mode == before_canonical.time_mode
            and after_canonical.expires_at == before_canonical.expires_at
            and type(after_canonical.used_bytes) is int and type(before_canonical.used_bytes) is int and after_canonical.used_bytes >= before_canonical.used_bytes
            and same_inbounds
        )
        if not central_match or not unrelated_preserved:
            return MutationResult("unknown", {**info, "stage": "client_readback", "credentials_match": central_match, "unrelated_fields_preserved": unrelated_preserved})
        inbound_match = await self._verify_inbound_credentials(identifier, inbound_ids, stable_candidate)
        return MutationResult(
            "success" if inbound_match else "unknown",
            {**info, "stage": "inbound_readback", "client_and_all_inbounds_match": inbound_match,
             "unrelated_fields_preserved": unrelated_preserved, "inbound_count": len(inbound_ids), "fully_disconnected": False,
             "ev03_verified": False},
            {"credentials_rotated": True, "existing_sessions_disconnected": False},
        )

    async def disconnect_existing_sessions(self, identifier: str, operation_id: str) -> MutationResult:
        # RFP EV-03 is absent: a changed UUID/credential is not proof that a
        # live Xray session has ended. No guessed endpoint or panel restart.
        return MutationResult(
            "unknown",
            {"reason": "EV-03_not_verified", "network_call_made": False,
             "fully_disconnected": False, "operation_id_present": bool(operation_id)},
            {"existing_sessions_disconnected": False},
        )

    async def set_traffic(self, identifier: str, mode: str, value: int | None, operation_id: str, *, before_write=None) -> MutationResult:
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        if mode == "unlimited" and value is None:
            mode = "set_quota_bytes"
        if mode not in {"set_quota_bytes", "reset_usage"}:
            return MutationResult("definite_failure", {"reason": "unsupported_traffic_mode"})
        state, wire, _ = await self._get_live_wire_client(identifier)
        if state != "found" or wire is None:
            return MutationResult("unknown", {"stage": "pre_read", "lookup": state})
        status = await self._update_status()
        if isinstance(status, MutationResult):
            return status
        if failure := self._legacy_scope_failure(status, wire):
            return failure
        try:
            before = self._canonical(wire)
            if mode == "set_quota_bytes":
                if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                    return MutationResult("definite_failure", {"reason": "invalid_quota_bytes"})
                payload = self._editable_payload(wire) if status.update_contract == LEGACY_UPDATE else {}
                # This API's totalGB field is byte-counted despite its legacy name.
                payload["totalGB"] = 0 if value is None else value
                if before_write is not None and not before_write():
                    return MutationResult("definite_failure", {"network_call_made": False})
                sent = await self._post_full_client(identifier, payload)
                if self._node_apply_unverified(sent):
                    return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
                if not self._api_ok(sent):
                    state = self._update_failure_state(sent)
                    return MutationResult(state, {"stage": "write", "http_status": sent.status_code})
                new_state, new_wire, read = await self._get_live_wire_client(identifier)
                if new_state != "found" or new_wire is None:
                    return MutationResult("unknown", {"stage": "readback", "lookup": new_state})
                after = self._canonical(new_wire)
                expected_mode, expected_bytes = normalize_volume(0 if value is None else value, zero_is_unlimited=True)
                matches = (
                    after.quota_mode == expected_mode and after.quota_bytes == expected_bytes
                    and type(after.used_bytes) is int and type(before.used_bytes) is int and after.used_bytes >= before.used_bytes
                    and after.time_mode == before.time_mode and after.expires_at == before.expires_at
                    and after.enabled == before.enabled
                    and after.subscription_id == before.subscription_id
                )
                return MutationResult("success" if matches else "unknown",
                                      {"stage": "readback", "quota_matches": after.quota_mode == expected_mode and after.quota_bytes == expected_bytes,
                                       "usage_preserved": type(after.used_bytes) is int and type(before.used_bytes) is int and after.used_bytes >= before.used_bytes,
                                       "expiry_preserved": after.time_mode == before.time_mode and after.expires_at == before.expires_at},
                                      {"quota_bytes": value, "usage_reset": False})

            if before_write is not None and not before_write():
                return MutationResult("definite_failure", {"network_call_made": False})
            sent = await self._request("POST", f"clients/resetTraffic/{quote(identifier, safe='')}")
            if self._node_apply_unverified(sent):
                return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
            if not self._api_ok(sent):
                state = self._update_failure_state(sent)
                return MutationResult(state, {"stage": "reset_write", "http_status": sent.status_code})
            read_state, read_wire, _ = await self._get_live_wire_client(identifier, traffic_first=True)
            if read_state != "found" or read_wire is None:
                return MutationResult("unknown", {"stage": "reset_client_readback", "lookup": read_state})
            after = self._canonical(read_wire)
            zeroed = after.used_bytes == 0
            quota_preserved = after.quota_mode == before.quota_mode and after.quota_bytes == before.quota_bytes
            expiry_preserved = after.time_mode == before.time_mode and after.expires_at == before.expires_at
            depleted = before.quota_mode == "finite" and before.quota_bytes is not None and before.used_bytes is not None and before.used_bytes >= before.quota_bytes
            enable_safe = depleted or after.enabled == before.enabled
            return MutationResult(
                "success" if zeroed and quota_preserved and expiry_preserved and enable_safe else "unknown",
                {"stage": "reset_readback", "counters_zero": zeroed, "quota_preserved": quota_preserved,
                 "expiry_preserved": expiry_preserved, "enable_after": after.enabled,
                 "enable_preserved_or_documented_depletion_reenable": enable_safe},
                {"quota_preserved": True, "expiry_preserved": True,
                 "may_reenable_if_quota_depleted": bool(depleted)},
            )
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "transport_or_readback"})
        except Exception:
            return MutationResult("unknown", {"stage": "normalization"})

    async def set_expiry(self, identifier: str, expires_at: int | None, operation_id: str, *, before_write=None) -> MutationResult:
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        try:
            panel_ms = expiry_seconds_to_panel_ms(expires_at)
        except (TypeError, ValueError):
            return MutationResult("definite_failure", {"reason": "invalid_expiry_seconds"})
        state, wire, _ = await self._get_live_wire_client(identifier)
        if state != "found" or wire is None:
            return MutationResult("unknown", {"stage": "pre_read", "lookup": state})
        status = await self._update_status()
        if isinstance(status, MutationResult):
            return status
        if failure := self._legacy_scope_failure(status, wire):
            return failure
        try:
            before = self._canonical(wire)
            payload = self._editable_payload(wire) if status.update_contract == LEGACY_UPDATE else {}
            payload["expiryTime"] = panel_ms
            if before_write is not None and not before_write():
                return MutationResult("definite_failure", {"network_call_made": False})
            sent = await self._post_full_client(identifier, payload)
            if self._node_apply_unverified(sent):
                return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
            if not self._api_ok(sent):
                state = self._update_failure_state(sent)
                return MutationResult(state, {"stage": "write", "http_status": sent.status_code})
            new_state, new_wire, read = await self._get_live_wire_client(identifier)
            if new_state != "found" or new_wire is None:
                return MutationResult("unknown", {"stage": "readback", "lookup": new_state})
            after = self._canonical(new_wire)
            expected_mode, expected_seconds = normalize_expiry(panel_ms, zero_is_unlimited=True)
            matches = (
                after.time_mode == expected_mode and after.expires_at == expected_seconds
                and after.quota_mode == before.quota_mode and after.quota_bytes == before.quota_bytes
                and type(after.used_bytes) is int and type(before.used_bytes) is int and after.used_bytes >= before.used_bytes
                and after.enabled == before.enabled
                and after.subscription_id == before.subscription_id
            )
            return MutationResult(
                "success" if matches else "unknown",
                {"stage": "readback", "expiry_matches": after.time_mode == expected_mode and after.expires_at == expected_seconds,
                 "quota_preserved": after.quota_mode == before.quota_mode and after.quota_bytes == before.quota_bytes,
                 "usage_preserved": type(after.used_bytes) is int and type(before.used_bytes) is int and after.used_bytes >= before.used_bytes},
                {"expires_at_utc_seconds": expires_at, "quota_preserved": True},
            )
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "transport_or_readback"})
        except Exception:
            return MutationResult("unknown", {"stage": "normalization"})


    async def _update_status(self) -> CanonicalServerStatus | MutationResult:
        """Only a failed observation can be retried. Never infer compatibility."""
        try:
            status = await self.verify_connection()
        except AdapterUnavailable:
            status = None
        if status and status.update_contract:
            return status
        transient = status is None or status.version_support == "unknown_needs_review"
        return MutationResult("definite_failure", {
            "stage": "version", "network_call_made": False, "retryable": transient,
            "reason": "panel_version_unavailable" if transient else "unsupported_panel_version"})

    def _legacy_scope_failure(self, status, wire):
        if status.update_contract == LEGACY_UPDATE:
            ids = self._snapshot_inbounds(wire)
            if not ids or not status.independent_inbounds or not status.independent_inbounds.issuperset(ids):
                return MutationResult("definite_failure", {
                    "stage": "scope", "network_call_made": False, "reason": "legacy_scope_unverified"})
        return None

    @staticmethod
    def _update_ack_kind(result):
        if not isinstance(result.payload, Mapping):
            return "bad_envelope"
        accepted = result.payload.get("success")
        if type(accepted) is not bool:
            return "bad_success_flag"
        if not 200 <= result.status_code < 300:
            return "http_rejected"
        if accepted:
            return "accepted"
        message = result.payload.get("msg")
        if not isinstance(message, str) or not message.strip():
            return "rejected_without_reason"
        if re.search(r"(?m)^inbound [0-9]{1,18}:", message[:2048], re.IGNORECASE):
            return "inbound_rejected"
        return "rejected_unspecified"

    async def extend_client(
        self, email: str, renewal_result: Mapping[str, Any], operation_id: str, *,
        expected_before: Mapping[str, Any] | None = None,
        before_write: Callable[[], bool] | None = None,
        observe: Callable | None = None,
    ) -> MutationResult:
        """Apply an approved renewal target, resetting counters only when required.

        A reset is independently read back before the replacement update. Any
        interruption after either write remains UNKNOWN for explicit reconciliation.
        """
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        if not isinstance(email, str) or not email:
            return MutationResult("definite_failure", {"reason": "invalid_email"})
        if not isinstance(renewal_result, Mapping):
            return MutationResult("definite_failure", {"reason": "invalid_renewal_result"})

        status = await self._update_status()
        if isinstance(status, MutationResult):
            return status
        contract = status.update_contract
        state, wire, _ = await self._get_live_wire_client(email)
        if state != "found" or wire is None:
            return MutationResult("definite_failure", {"stage": "pre_read", "lookup": state, "network_call_made": False, "retryable": True})
        if failure := self._legacy_scope_failure(status, wire):
            return failure
        wire_started = False
        try:
            before = self._canonical(wire)
            if observe is not None:
                observe("before", client=before, inbounds=self._snapshot_inbounds(wire))
            if not self._matches_before(before, expected_before):
                return MutationResult("definite_failure", {"network_call_made": False})
            if before.used_bytes is None:
                return MutationResult("unknown", {"stage": "pre_read", "reason": "usage_unavailable"})

            quota_mode = renewal_result.get("quota_mode")
            quota_bytes = renewal_result.get("quota_bytes")
            if quota_mode == "unlimited":
                panel_quota = 0
            elif (quota_mode == "finite" and isinstance(quota_bytes, int)
                  and not isinstance(quota_bytes, bool) and quota_bytes > 0):
                panel_quota = quota_bytes
            else:
                return MutationResult("definite_failure", {"reason": "invalid_renewal_quota"})
            target_expiry = renewal_result.get("expires_at")
            try:
                if renewal_result.get("time_mode") == "on_hold":
                    from .models import supports_first_usage
                    panel_expiry = renewal_result.get("on_hold_expiry_ms")
                    if (not supports_first_usage(status) or target_expiry is not None
                            or type(panel_expiry) is not int or not -3650 * 86400000 <= panel_expiry < 0
                            or panel_expiry % 86400000 or renewal_result.get("usage_intent") != "reset"
                            or renewal_result.get("renewal_method") != "reset_volume_time"):
                        return MutationResult("definite_failure", {"reason": "unsupported_delayed_reset",
                                                                   "network_call_made": False})
                else:
                    panel_expiry = expiry_seconds_to_panel_ms(target_expiry)
            except (TypeError, ValueError):
                return MutationResult("definite_failure", {"reason": "invalid_renewal_expiry"})

            target_used = renewal_result.get("used_bytes", before.used_bytes)
            if (isinstance(target_used, bool) or not isinstance(target_used, int)
                    or target_used < 0 or target_used > before.used_bytes):
                return MutationResult("definite_failure", {"reason": "unsupported_usage_target"})
            intent = renewal_result.get("usage_intent")
            if intent is None:
                # Compatibility for existing adapter callers, not paid jobs.
                intent = "reset" if target_used == 0 and before.used_bytes > 0 else "preserve"
            if intent not in {"preserve", "reset"} or (intent == "reset" and target_used != 0):
                return MutationResult("definite_failure", {"reason": "unsupported_usage_intent", "network_call_made": False})
            method = renewal_result.get("renewal_method")
            if expected_before and method in {"reset_time_add_volume", "add_both"}:
                quoted_usage = expected_before["used_bytes"]
                basis = min if method == "reset_time_add_volume" else max
                if basis(before.quota_bytes, before.used_bytes) != basis(before.quota_bytes, quoted_usage):
                    return MutationResult("definite_failure", {"reason": "approved_volume_changed", "network_call_made": False})
            reset_needed = intent == "reset" and (observe is None or before.used_bytes > 0)
            payload = self._editable_payload(wire) if contract == LEGACY_UPDATE else {}

            expected_enabled = before.enabled
            if reset_needed:
                if before_write is not None and not before_write():
                    return MutationResult("definite_failure", {"network_call_made": False})
                if observe is not None:
                    observe("reset_dispatch")
                wire_started = True
                reset = await self._request(
                    "POST", f"clients/resetTraffic/{quote(email, safe='')}"
                )
                if observe is not None:
                    observe("reset_ack", status=reset.status_code, accepted=self._api_ok(reset),
                            node_pending=self._node_apply_unverified(reset))
                if self._node_apply_unverified(reset):
                    return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
                if not self._api_ok(reset):
                    return MutationResult("unknown", {
                        "stage": "reset_write", "http_status": reset.status_code,
                        "partial_application_possible": True,
                    })

                reset_state, reset_wire, _ = await self._get_live_wire_client(email, traffic_first=True)
                if reset_state != "found" or reset_wire is None:
                    return MutationResult("unknown", {"stage": "post_reset_client_readback", "lookup": reset_state})
                reset_client = self._canonical(reset_wire)
                if reset_client.used_bytes != 0:
                    return MutationResult("unknown", {"stage": "reset_readback", "counters_zero": False})
                if (reset_client.quota_mode != before.quota_mode
                        or reset_client.quota_bytes != before.quota_bytes
                        or reset_client.time_mode != before.time_mode
                        or reset_client.expires_at != before.expires_at
                        or reset_client.subscription_id != before.subscription_id
                        or reset_client.credential_revision != before.credential_revision
                        or self._snapshot_inbounds(reset_wire) != self._snapshot_inbounds(wire)):
                    return MutationResult("unknown", {
                        "stage": "post_reset_client_readback",
                        "unrelated_fields_preserved": False,
                    })
                if reset_client.enabled is None:
                    return MutationResult("unknown", {
                        "stage": "post_reset_client_readback", "enable_state_unavailable": True,
                    })
                # resetTraffic may re-enable a client depleted by quota. Preserve
                # the state returned by the panel instead of writing the stale flag.
                if observe is not None:
                    observe("after_reset", client=reset_client, inbounds=self._snapshot_inbounds(reset_wire))
                if reset_client.enabled != before.enabled:
                    depleted = (before.quota_mode == "finite" and before.quota_bytes is not None
                                and before.used_bytes >= before.quota_bytes)
                    if not (before.enabled is False and reset_client.enabled is True and depleted):
                        return MutationResult("unknown", {"stage": "post_reset_enable_changed"})
                expected_enabled = reset_client.enabled
                if contract == LEGACY_UPDATE:
                    payload = self._editable_payload(reset_wire)

            payload["totalGB"] = panel_quota
            payload["expiryTime"] = panel_expiry
            if before_write is not None and not before_write():
                if reset_needed:
                    return MutationResult("unknown", {"reason": "scope_changed_after_reset"})
                return MutationResult("definite_failure", {"network_call_made": False})
            if observe is not None:
                observe("update_dispatch", update_contract=contract)
            wire_started = True
            sent = await self._post_full_client(email, payload)
            if observe is not None:
                observe("update_ack", status=sent.status_code, accepted=self._api_ok(sent),
                        node_pending=self._node_apply_unverified(sent),
                        update_contract=contract, ack_kind=self._update_ack_kind(sent))
            if self._node_apply_unverified(sent):
                return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
            if not self._api_ok(sent):
                return MutationResult(self._update_failure_state(sent), {
                    "stage": "write", "http_status": sent.status_code,
                    "reset_already_applied": reset_needed,
                })

            read_state, read_wire, read = await self._get_live_wire_client(email, force_traffic=True)
            if read_state != "found" or read_wire is None:
                return MutationResult("unknown", {"stage": "client_readback", "lookup": read_state})
            after = self._canonical(read_wire)
            if observe is not None:
                observe("adapter_readback", client=after, inbounds=self._snapshot_inbounds(read_wire))
            actual_used = after.used_bytes

            expected_quota_mode, expected_quota = normalize_volume(panel_quota, zero_is_unlimited=True)
            expected_time_mode, expected_expiry = normalize_expiry(panel_expiry, zero_is_unlimited=True)
            expiry_matches = (after.time_mode == expected_time_mode and after.expires_at == expected_expiry
                              and (panel_expiry >= 0 or after.on_hold_expiry_ms == panel_expiry))
            matches = (
                after.quota_mode == expected_quota_mode
                and after.quota_bytes == expected_quota
                and expiry_matches
                and after.enabled == expected_enabled
                and after.subscription_id == before.subscription_id
                and after.credential_revision == before.credential_revision
                and self._snapshot_inbounds(read_wire) == self._snapshot_inbounds(wire)
                and (reset_needed or actual_used >= before.used_bytes)
            )
            return MutationResult(
                "success" if matches else "unknown",
                {"stage": "readback", "renewal_matches": matches,
                 "quota_matches": after.quota_mode == expected_quota_mode and after.quota_bytes == expected_quota,
                 "expiry_matches": expiry_matches,
                 "usage_matches": reset_needed or actual_used >= before.used_bytes,
                 "reset_zero_observed": reset_needed,
                 "enable_preserved_or_panel_reset_effect": after.enabled == expected_enabled,
                 "http_status": read.status_code if read else None},
                {"quota_bytes": expected_quota, "expires_at": expected_expiry,
                 **({"on_hold_expiry_ms": panel_expiry} if panel_expiry < 0 else {}),
                 "used_bytes": target_used,
                 "may_reenable_if_depleted": bool(reset_needed and before.quota_mode == "finite"
                                                   and before.quota_bytes is not None
                                                   and before.used_bytes >= before.quota_bytes)},
            )
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "pre_read_reset_write_or_readback"})
        except (TypeError, ValueError):
            return MutationResult("unknown" if wire_started else "definite_failure",
                                  {"reason": "invalid_renewal_target", "network_call_made": wire_started})
        except Exception:
            return MutationResult("unknown", {"stage": "renewal_normalization"})
        
    async def get_inbound_traffic(self, inbound_id: int) -> Mapping[str, Any]:
        """Return normalized traffic counters from the authoritative inbound GET."""
        if isinstance(inbound_id, bool) or not isinstance(inbound_id, int) or inbound_id <= 0:
            raise ValueError("inbound_id must be a positive integer")
        result = await self._request("GET", f"inbounds/get/{inbound_id}")
        obj = self._obj(result)
        if not isinstance(obj, Mapping):
            raise AdapterUnavailable("inbound GET returned a malformed object")
        def nonnegative(name: str, default: int = 0) -> int:
            value = obj.get(name, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AdapterUnavailable("inbound traffic field is malformed: " + name)
            return value
        return {
            "inbound_id": inbound_id,
            "up_bytes": nonnegative("up"),
            "down_bytes": nonnegative("down"),
            "total_bytes": nonnegative("up") + nonnegative("down"),
            "last_traffic_reset": nonnegative("lastTrafficResetTime", 0),
            "observed_at": int(self._clock()),
        }

    async def list_inbounds(self) -> list[dict[str, Any]]:
        """Return inbounds with the metadata selection and node scope need.

        Read-only.  Each row carries remark, port, protocol, transport,
        node identity and whether a fresh client can be sold on it, so
        same-named inbounds on different nodes are distinguishable and the
        expected node-ack set can be derived (SVC-32/SVC-41).
        """
        result = await self._request("GET", "inbounds/list")
        rows = self._obj(result)
        if not isinstance(rows, list):
            raise AdapterUnavailable("inbounds/list returned a malformed object")
        inbounds: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            inbound_id = row.get("id")
            if isinstance(inbound_id, bool) or not isinstance(inbound_id, int) or inbound_id <= 0:
                continue
            port = row.get("port")
            protocol = str(row.get("protocol") or "").strip().lower()
            node_id = row.get("nodeId", row.get("node_id"))
            node_id = node_id if type(node_id) is int and node_id > 0 else None
            stream = row.get("streamSettings")
            if isinstance(stream, str):
                try:
                    stream = json.loads(stream)
                except (TypeError, ValueError):
                    stream = None
            transport = security = None
            if isinstance(stream, Mapping):
                transport = str(stream.get("network") or "").strip().lower() or None
                security = str(stream.get("security") or "").strip().lower() or None
            enabled = row.get("enable") is True
            inbounds.append({
                "id": inbound_id,
                "remark": str(row.get("remark") or ""),
                "protocol": protocol,
                "port": port if type(port) is int and 1 <= port <= 65535 else None,
                "enable": enabled,
                "node_id": node_id,
                "nodeId": node_id,
                "node_name": str(row.get("nodeName") or row.get("node_name") or "") or None,
                "transport": transport,
                "security": security,
                "listen": str(row.get("listen") or "") or None,
                "sellable": enabled and protocol in {"vless", "vmess"},
            })
        return sorted(inbounds, key=lambda item: item["id"])

    async def add_traffic_and_days(
        self, email: str, add_bytes: int, add_days: int, *,
        expected_before: Mapping[str, Any] | None = None,
        expected_target: Mapping[str, Any] | None = None,
        before_write: Callable[[], bool] | None = None,
        observe: Callable | None = None,
    ) -> MutationResult:
        """Add paid quota and days while preserving use; reconcile exact RFP targets."""
        if not isinstance(email, str) or not email:
            return MutationResult("definite_failure", {"reason": "invalid_email"})
        if isinstance(add_bytes, bool) or not isinstance(add_bytes, int) or add_bytes < 0:
            return MutationResult("definite_failure", {"reason": "invalid_add_bytes"})
        if isinstance(add_days, bool) or not isinstance(add_days, int) or add_days < 0:
            return MutationResult("definite_failure", {"reason": "invalid_add_days"})
        if add_bytes == 0 and add_days == 0:
            return MutationResult("definite_failure", {"reason": "empty_adjustment"})
        state, wire, _ = await self._get_live_wire_client(email)
        if state != "found" or wire is None:
            return MutationResult("definite_failure", {"stage": "pre_read", "lookup": state, "network_call_made": False, "retryable": True})
        try:
            before = self._canonical(wire)
            if observe is not None:
                observe("before", client=before, inbounds=self._snapshot_inbounds(wire))
            if not self._matches_before(before, expected_before):
                return MutationResult("definite_failure", {"network_call_made": False})
            if before.time_mode == "on_hold" and add_days:
                return MutationResult("definite_failure", {"reason": "on_hold_days_forbidden"})
            quota_delta = 0
            target_quota = before.quota_bytes
            if before.quota_mode == "finite" and add_bytes:
                if before.quota_bytes is None or before.used_bytes is None:
                    return MutationResult("unknown", {"stage": "pre_read", "reason": "quota_or_usage_unavailable"})
                # If a client is already over quota, add enough headroom to
                # deliver V bytes beyond U. Otherwise this reduces to Q + V.
                target_quota = max(before.quota_bytes, before.used_bytes) + add_bytes
                quota_delta = target_quota - before.quota_bytes
            # bulkAdjust *shifts* the current expiry by addDays; it does not
            # restart from now (SVC-55).  An already-expired client therefore
            # gains days from its old expiry, which callers must price/show.
            expected_expiry = before.expires_at
            if before.time_mode == "dated" and add_days:
                expected_expiry = (before.expires_at or 0) + add_days * 86400

            if expected_target is not None and (
                (target_quota, expected_expiry) != (expected_target["quota_bytes"], expected_target["expires_at"])
                or any(getattr(before, key, None) != value for key, value in expected_target.items()
                       if key not in {"quota_bytes", "expires_at", "used_bytes"})
            ):
                return MutationResult("definite_failure", {"network_call_made": False})
            if before_write is not None and not before_write():
                return MutationResult("definite_failure", {"network_call_made": False})
            if observe is not None:
                observe("update_dispatch")
            sent = await self._request(
                "POST", "clients/bulkAdjust",
                json_body={"emails": [email], "addBytes": quota_delta, "addDays": add_days},
            )
            if observe is not None:
                observe("update_ack", status=sent.status_code, accepted=self._api_ok(sent),
                        node_pending=self._node_apply_unverified(sent))
            if self._node_apply_unverified(sent):
                return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
            if not self._api_ok(sent):
                return MutationResult("unknown", {
                    "stage": "bulk_adjust", "http_status": sent.status_code,
                    "partial_application_possible": True,
                })
            read_state, read_wire, read = await self._get_live_wire_client(email)
            if read_state != "found" or read_wire is None:
                return MutationResult("unknown", {"stage": "readback", "lookup": read_state})
            after = self._canonical(read_wire)
            if observe is not None:
                observe("adapter_readback", client=after, inbounds=self._snapshot_inbounds(read_wire))
            usage_ok = before.used_bytes is not None and type(after.used_bytes) is int and type(before.used_bytes) is int and after.used_bytes >= before.used_bytes
            quota_ok = (
                (before.quota_mode == "unlimited" and after.quota_mode == "unlimited")
                or (before.quota_mode == "finite" and after.quota_mode == "finite"
                    and after.quota_bytes == target_quota)
            )
            expiry_ok = (
                after.time_mode == before.time_mode and after.expires_at == expected_expiry
            )
            # Upstream auto re-enables a client that was auto-disabled by
            # depletion once the adjustment lifts the depletion; a manually
            # disabled (not depleted) client must stay disabled (SVC-55).
            now_s = int(self._clock())
            depleted_before = bool(
                (before.quota_mode == "finite" and before.quota_bytes is not None
                 and before.used_bytes is not None and before.used_bytes >= before.quota_bytes)
                or (before.time_mode == "dated" and (before.expires_at or 0) <= now_s))
            depleted_after = bool(
                (after.quota_mode == "finite" and after.quota_bytes is not None
                 and after.used_bytes is not None and after.used_bytes >= after.quota_bytes)
                or (after.time_mode == "dated" and (after.expires_at or 0) <= now_s))
            expected_enabled = before.enabled
            if before.enabled is False and depleted_before and not depleted_after:
                expected_enabled = True
            enable_ok = after.enabled == expected_enabled
            reconciled = (usage_ok and quota_ok and expiry_ok and enable_ok
                          and after.subscription_id == before.subscription_id
                          and after.credential_revision == before.credential_revision
                          and self._snapshot_inbounds(read_wire) == self._snapshot_inbounds(wire)
                          and after.on_hold_expiry_ms == before.on_hold_expiry_ms)
            return MutationResult(
                "success" if reconciled else "unknown",
                {"stage": "readback", "quota_adjusted": quota_ok, "expiry_adjusted": expiry_ok,
                 "usage_preserved": usage_ok, "enable_matches": enable_ok,
                 "auto_reenabled_after_depletion": bool(
                     before.enabled is False and expected_enabled is True),
                 "expiry_shift_basis": "current_expiry",
                 "http_status": read.status_code if read else None},
                {"add_bytes": add_bytes, "add_days": add_days,
                 "quota_bytes": target_quota, "expires_at": expected_expiry},
            )
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "transport_or_readback"})
        except Exception:
            return MutationResult("unknown", {"stage": "addon_normalization"})

    
    async def create_client(self, spec: ClientCreateSpec) -> MutationResult:
        """Create only a pre-identified client with durably sealed credentials and read-back."""
        if not isinstance(spec, Mapping):
            return MutationResult("definite_failure", {"reason": "invalid_client_spec"})
        operation_id = spec.get("operation_id")
        email = spec.get("email")
        inbound_ids = spec.get("inbound_ids")
        if not isinstance(operation_id, str) or not operation_id.strip():
            return MutationResult("definite_failure", {"reason": "operation_id_required"})
        if not isinstance(email, str) or not email.strip():
            return MutationResult("definite_failure", {"reason": "stable_external_identifier_required"})
        if (not isinstance(inbound_ids, (list, tuple)) or not inbound_ids
                or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in inbound_ids)
                or len(set(inbound_ids)) != len(inbound_ids)):
            return MutationResult("definite_failure", {"reason": "invalid_inbound_scope"})
        on_first_connect = spec.get("on_first_connect")
        if not isinstance(on_first_connect, bool):
            return MutationResult("definite_failure", {"reason": "on_first_connect_must_be_explicit"})
        if on_first_connect and (type(spec.get("duration_seconds")) is not int
                                 or not 86400 <= spec["duration_seconds"] <= 3650 * 86400
                                 or spec["duration_seconds"] % 86400
                                 or spec.get("expires_at") != -spec["duration_seconds"]):
            return MutationResult("definite_failure", {
                "reason": "first_connect_expiry_requires_evidence",
                "network_call_made": False,
            })
        duration = spec.get("duration_seconds")
        if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
            return MutationResult("definite_failure", {"reason": "invalid_duration_seconds"})
        quota_mode = spec.get("quota_mode")
        quota_bytes = spec.get("quota_bytes")
        if quota_mode == "unlimited":
            total_bytes = 0
        elif (quota_mode == "finite" and isinstance(quota_bytes, int)
              and not isinstance(quota_bytes, bool) and quota_bytes > 0):
            total_bytes = quota_bytes
        else:
            return MutationResult("definite_failure", {"reason": "invalid_quota_target"})
        comment = spec.get("comment")
        if not isinstance(comment, str):
            return MutationResult("definite_failure", {"reason": "invalid_comment"})
        enabled = spec.get("enable", True)
        if not isinstance(enabled, bool):
            return MutationResult("definite_failure", {"reason": "invalid_enable_state"})
        try:
            candidate = self._normalize_credential_candidate(spec.get("candidate_credentials"))
        except (TypeError, ValueError):
            return MutationResult("definite_failure", {"reason": "invalid_candidate_credentials"})
        if not candidate:
            return MutationResult("definite_failure", {"reason": "candidate_credentials_required"})
        if self._operation_preflight is None:
            return MutationResult("definite_failure", {
                "reason": "encrypted_candidate_preflight_not_configured",
                "network_call_made": False,
            })

        # Never let 3X-UI's documented re-add behavior reuse another client's
        # stored ID/passwords on the requested external identifier.
        lookup, _, lookup_response = await self._get_wire_client(email)
        if lookup == "found":
            return MutationResult("definite_failure", {
                "reason": "external_identifier_conflict",
                "network_call_made": False,
            })
        if lookup != "not_found":
            return MutationResult("unknown", {"stage": "collision_pre_read", "reason": "create_collision_lookup_unavailable",
                                              "http_status": lookup_response.status_code if lookup_response else None,
                                              "network_call_made": False, "retryable": True})

        now_s = int(self._clock())
        expires_at = spec.get("expires_at", now_s + duration)
        if on_first_connect:
            from .models import supports_first_usage
            if not supports_first_usage(await self._update_status()):
                return MutationResult("definite_failure", {"stage": "version", "network_call_made": False})
        if now_s <= 0 or type(expires_at) is not int or (not on_first_connect and not now_s < expires_at <= 253402300799):
            return MutationResult("definite_failure", {"reason": "invalid_expiry", "network_call_made": False})

        stable_request = {
            "email": email,
            "inbound_ids": list(inbound_ids),
            "quota_mode": quota_mode,
            "quota_bytes": total_bytes,
            "duration_seconds": duration,
            "comment": comment,
            "credentials": candidate,
        }
        if "expires_at" in spec:
            stable_request["expires_at"] = expires_at
        try:
            prepared = bool(self._operation_preflight(operation_id, stable_request, "client_create"))
        except Exception:
            prepared = False
        if not prepared:
            return MutationResult("definite_failure", {
                "reason": "encrypted_create_candidate_not_confirmed",
                "network_call_made": False,
            })

        expiry_ms = expires_at * 1000
        tg_id = spec.get("tg_id", 0)
        limit_ip = spec.get("limit_ip", 0)
        limit_hwid = spec.get("limit_hwid", 0)
        for name, value in (("tg_id", tg_id), ("limit_ip", limit_ip), ("limit_hwid", limit_hwid)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return MutationResult("definite_failure", {"reason": "invalid_" + name})

        client = {
            "email": email,
            "totalGB": total_bytes,
            "expiryTime": expiry_ms,
            "tgId": tg_id,
            "limitIp": limit_ip,
            "limitHwid": limit_hwid,
            "enable": enabled,
            "comment": comment,
        }
        client.update(candidate)
        try:
            sent = await self._request(
                "POST", "clients/add",
                json_body={"client": client, "inboundIds": list(inbound_ids)},
            )
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "create_write", "reason": "create_transport_unknown"})
        if self._node_apply_unverified(sent, spec.get("expected_node_ids")):
            return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
        if not self._api_ok(sent):
            return MutationResult("unknown", {
                "stage": "create_write", "http_status": sent.status_code,
                "partial_application_possible": True,
            })

        diagnostics = {}
        actual = await self._read_created_client(
            email, inbound_ids, candidate, total_bytes, expires_at, comment, enabled, diagnostics,
        )
        return MutationResult(
            "success" if actual is not None else "unknown",
            diagnostics,
            {"client_created": actual is not None, "inbound_ids": list(inbound_ids)},
        )

    async def read_created_client(self, spec: ClientCreateSpec) -> CanonicalClient | None:
        client, _ = await self.read_created_client_with_evidence(spec)
        return client

    async def read_created_client_with_evidence(self, spec: ClientCreateSpec):
        """Read only the exact frozen target and return value-free diagnostics."""
        candidate = self._normalize_credential_candidate(spec["candidate_credentials"])
        diagnostics = {}
        client = await self._read_created_client(
            spec["email"], spec["inbound_ids"], candidate, spec["quota_bytes"] or 0,
            spec["expires_at"], spec["comment"], True, diagnostics,
        )
        return client, diagnostics

    async def _read_created_client(self, email, inbound_ids, candidate, total_bytes, expires_at, comment, enabled,
                                   diagnostics):
        state, wire, read = await self._get_wire_client(email)
        diagnostics.update(stage="create_readback", http_status=read.status_code if read else None)
        if state != "found" or wire is None:
            diagnostics["reason"] = "create_record_absent" if state == "not_found" else "create_lookup_unavailable"
            return None
        try:
            actual = self._canonical(wire)
        except AdapterUnavailable:
            diagnostics["reason"] = "create_record_malformed"
            return None
        quota_mode, quota_bytes = normalize_volume(total_bytes, zero_is_unlimited=True)
        inbound_readback = wire.get("inboundIds")
        flags = {
            "identity_mismatch": actual.ref[2] != email,
            "enable_mismatch": actual.enabled is not enabled,
            "volume_mismatch": (actual.quota_mode, actual.quota_bytes) != (quota_mode, quota_bytes),
            "expiry_mismatch": ((actual.time_mode, actual.expires_at, actual.on_hold_expiry_ms) != (
                                    ("on_hold", None, expires_at * 1000) if expires_at < 0 else ("dated", expires_at, None))
                                or wire.get("expiryTime") != expires_at * 1000),
            "comment_mismatch": wire.get("comment") != comment,
            "inbounds_mismatch": (not isinstance(inbound_readback, list)
                                  or any(type(item) is not int for item in inbound_readback)
                                  or sorted(inbound_readback) != sorted(inbound_ids)),
            "connection_mismatch": any(
                (self._connection_id(wire, record=True) if name == "id" else wire.get(name)) != value
                for name, value in candidate.items()
            ),
            "subscription_invalid": re.fullmatch(r"[A-Za-z0-9_-]{1,128}", actual.subscription_id or "") is None,
        }
        if any(flags.values()):
            diagnostics.update(reason="create_record_mismatch", **flags)
            return None
        if not await self._verify_inbound_credentials(
            email, list(inbound_ids), candidate, uuid_protocols_only=False,
        ):
            diagnostics["reason"] = "create_inbound_proof_unavailable"
            return None
        diagnostics["client_matches"] = True
        return actual

    async def set_client_enabled(self, identifier: str, enabled: bool, operation_id: str, *, before_write=None) -> MutationResult:
        if not isinstance(identifier, str) or not identifier or not isinstance(enabled, bool):
            return MutationResult("definite_failure", {"reason": "invalid_enable_request"})
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        read_client = self._get_live_wire_client if before_write else self._get_wire_client
        lookup, wire, _ = await read_client(identifier)
        if lookup == "not_found":
            return MutationResult("definite_failure", {"reason": "exact_client_not_found", "network_call_made": False})
        if lookup != "found" or wire is None:
            return MutationResult("unknown", {"stage": "enable_pre_read", "lookup": lookup})
        status = await self._update_status()
        if isinstance(status, MutationResult):
            return status
        if failure := self._legacy_scope_failure(status, wire):
            return failure
        try:
            before = self._canonical(wire)
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "enable_pre_read_mapping"})
        if before_write:
            bindings = self._snapshot_inbounds(wire)
            immutable = {key: wire.get(key) for key in ("email", "uuid", "id", "subId", "password", "flow",
                                                        "totalGB", "expiryTime", "limitIp")}
            if not bindings or not before_write(before, bindings):
                return MutationResult("definite_failure", {"reason": "binding_changed", "network_call_made": False})
        endpoint = "clients/bulkEnable" if enabled else "clients/bulkDisable"
        try:
            sent = await self._request("POST", endpoint, json_body={"emails": [identifier]})
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "enable_write", "ack": "transport_error"})
        info = self._write_receipt(sent, "enable_write")
        info["contract"] = status.update_contract
        if not self._api_ok(sent) or info.get("node_apply_unverified"):
            return MutationResult("unknown", {**info, "partial_application_possible": True})
        report = sent.payload.get("obj")
        if isinstance(report, Mapping) and ("changed" in report or "skipped" in report):
            if (type(report.get("changed")) is not int or report["changed"] != 1
                    or report.get("skipped") not in (None, [])):
                return MutationResult("unknown", {**info, "ack": "bulk_incomplete"})
        state, wire, read = await read_client(identifier)
        if state != "found" or wire is None:
            return MutationResult("unknown", {**info, "stage": "enable_readback", "lookup": state})
        try:
            after = self._canonical(wire)
        except AdapterUnavailable:
            return MutationResult("unknown", {**info, "stage": "enable_readback_mapping"})
        matches = after.ref == before.ref and after.enabled is enabled
        if before_write:
            matches = (matches and self._snapshot_inbounds(wire) == bindings
                       and all(wire.get(k) == v for k, v in immutable.items())
                       and after.used_bytes >= before.used_bytes)
        return MutationResult(
            "success" if matches else "unknown",
            {**info, "stage": "enable_readback", "enable_matches": matches,
             "read_status": read.status_code if read else None},
            {"enabled": enabled, "exact_client_ref": before.ref},
        )

    async def delete_client(self, identifier: str, operation_id: str) -> MutationResult:
        if not isinstance(identifier, str) or not identifier:
            return MutationResult("definite_failure", {"reason": "invalid_email"})
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        lookup, wire, _ = await self._get_wire_client(identifier)
        if lookup == "not_found":
            return MutationResult("definite_failure", {"reason": "exact_client_not_found", "network_call_made": False})
        if lookup != "found" or wire is None:
            return MutationResult("unknown", {"stage": "delete_pre_read", "lookup": lookup})
        try:
            before = self._canonical(wire)
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "delete_pre_read_mapping"})
        try:
            sent = await self._request("POST", f"clients/del/{quote(identifier, safe='')}",
                                       params={"keepTraffic": 1})
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "delete_write"})
        if self._node_apply_unverified(sent):
            return MutationResult("unknown", {"reason": "node_apply_unverified", "node_apply_unverified": True})
        if not self._api_ok(sent):
            return MutationResult("unknown", {"stage": "delete_write", "http_status": sent.status_code,
                                              "partial_application_possible": True})
        state, after_wire, read = await self._get_wire_client(identifier)
        if state == "not_found":
            return MutationResult("success", {
                "stage": "delete_readback", "lookup": state,
                "http_status": read.status_code if read else None,
                "deleted_client_ref": before.ref,
            }, {"client_deleted": True})
        if state != "found" or after_wire is None:
            return MutationResult("unknown", {"stage": "delete_readback", "lookup": state})
        try:
            after = self._canonical(after_wire)
        except AdapterUnavailable:
            return MutationResult("unknown", {"stage": "delete_readback_mapping"})
        return MutationResult("unknown", {
            "stage": "delete_readback", "same_identifier_still_present": True,
            "same_canonical_ref": after.ref == before.ref,
        }, {"client_deleted": False})

    async def add_addon(self, identifier: str, target: dict, operation_id: str) -> MutationResult:
        if not isinstance(operation_id, str) or not operation_id:
            return MutationResult("definite_failure", {"reason": "invalid_operation_id"})
        if not isinstance(target, Mapping):
            return MutationResult("definite_failure", {"reason": "invalid_addon_target"})
        add_bytes = target.get("add_bytes", target.get("quota_bytes", 0))
        add_days = target.get("add_days", target.get("days", 0))
        return await self.add_traffic_and_days(identifier, add_bytes, add_days)

    # Other C11 operations remain intentionally unavailable in this adapter
    # batch; no unsupported operation is translated into a guessed HTTP call.
    async def renew_client(self, identifier: str, target: dict, operation_id: str) -> MutationResult:
        if not isinstance(target, Mapping):
            return MutationResult("definite_failure", {"reason": "invalid_renewal_target"})
        return await self.extend_client(identifier, target, operation_id)

    async def reconcile(self, operation: dict) -> ReconcileResult:
        return ReconcileResult("still_unknown", {"reason": "operation_ledger_reconciliation_not_bound_to_adapter"})
