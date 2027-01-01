"""Fresh, ACL-gated account snapshots and message-only card refreshes."""
from __future__ import annotations

import inspect
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

import access_service
import config
import database
from telegram import InlineKeyboardMarkup

from ui_v52 import button, render_page


class AccountCardError(RuntimeError):
    pass


class AccountCardDenied(AccountCardError, PermissionError):
    pass


@dataclass(frozen=True)
class AccountCard:
    account_id: int
    text: str
    reply_markup: InlineKeyboardMarkup | None
    snapshot: Mapping[str, Any]
    status: str
    observed_at: int

    def as_dict(self) -> dict[str, Any]:
        return {"account_id": self.account_id, "text": self.text,
                "reply_markup": self.reply_markup, "snapshot": dict(self.snapshot),
                "status": self.status, "observed_at": self.observed_at}


def _actor_id(ctx: Any) -> int:
    value = ctx.get("actor_tg_id", ctx.get("telegram_id")) if isinstance(ctx, Mapping) else getattr(ctx, "actor_tg_id", getattr(ctx, "telegram_id", None))
    if isinstance(value, bool):
        raise AccountCardDenied("invalid actor")
    try:
        actor = int(value)
    except (TypeError, ValueError):
        raise AccountCardDenied("invalid actor") from None
    if actor <= 0:
        raise AccountCardDenied("invalid actor")
    return actor


def _is_root(ctx: Any) -> bool:
    try:
        root_id = int(getattr(config, "ADMIN_TELEGRAM_ID", 0) or 0)
    except (TypeError, ValueError):
        root_id = 0
    return root_id > 0 and _actor_id(ctx) == root_id


def _load_account(account_id: int) -> dict[str, Any] | None:
    with database.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
            (account_id,),
        ).fetchone()
        if row is None: return None
        account = dict(row)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='account_sync_observations'").fetchone():
            columns={r[1] for r in conn.execute('PRAGMA table_info(account_sync_observations)')}
            if {'state_json', 'observed_at'} <= columns:
                meta = conn.execute(
                    "SELECT state_json,observed_at FROM account_sync_observations WHERE account_id=?",
                    (account_id,),
                ).fetchone()
                if meta and meta[0]:
                    import json
                    value=json.loads(meta[0])
                    if value.get('account_revision')==account.get('revision'):
                        account['_sync_observation'] = value
                        account['_sync_time'] = meta[1]
        return account


async def _await(value):
    return await value if inspect.isawaitable(value) else value


def _format_bytes(value: int | None) -> str:
    if type(value) is not int or value < 0:
        return "نامعلوم"
    amount = value
    if amount >= 1024 ** 3:
        return f"{amount / (1024 ** 3):.2f} GiB"
    if amount >= 1024 ** 2:
        return f"{amount / (1024 ** 2):.1f} MiB"
    return f"{amount} B"


#: Iran has not observed daylight saving since 2022, so a fixed offset is exact and
#: avoids depending on a tzdata database being present in the image.
TEHRAN = timezone(timedelta(hours=3, minutes=30))

#: Below this, a number is a duration or a placeholder (``0``), not a real timestamp.
_EPOCH_FLOOR = 1_000_000_000


def _deadline_seconds(value: Any) -> int | None:
    """Local XUI rows may use milliseconds, adapter DTOs use seconds."""
    if isinstance(value, bool):
        return None
    try:
        epoch = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if 1_000_000_000_000 <= epoch < 10_000_000_000_000:
        epoch //= 1000
    return epoch if _EPOCH_FLOOR <= epoch <= 9_999_999_999 else None


def _format_epoch(value: Any) -> str:
    epoch = _deadline_seconds(value)
    if epoch is None:
        return ""
    try:
        return datetime.fromtimestamp(epoch, TEHRAN).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return ""


def _remaining_days(expires_at: Any, now: int) -> str:
    epoch = _deadline_seconds(expires_at)
    if epoch is None:
        return ""
    days = (epoch - int(now)) // 86400
    return f"{days} روز باقی‌مانده" if days >= 0 else f"{abs(days)} روز گذشته"


def _cached_lines(account: Mapping[str, Any], now: int) -> list[str]:
    """Body lines rebuilt from the local ``accounts`` row when the panel is silent.

    The row is the last thing the platform itself wrote, so it is a far better answer
    than a blank error: the operator still sees whether the account is enabled, how
    much traffic it was sold and when it was due. It is labelled as cached so nobody
    mistakes it for a fresh panel read.
    """
    lines: list[str] = []
    meta=account.get('_sync_observation')
    if isinstance(meta, Mapping):
        lines.append("زمان ثبت محلی: " + (_format_epoch(account.get("_sync_time")) or "نامعلوم"))
        enabled=meta.get('enabled')
        lines.append('وضعیت: '+('فعال' if enabled is True else 'غیرفعال' if enabled is False else 'نامعلوم'))
        quota='نامحدود' if meta.get('quota_mode')=='unlimited' else _format_bytes(meta.get('quota_bytes')) if meta.get('quota_mode')=='finite' else 'نامعلوم'
        lines.append('مصرف: '+_format_bytes(meta.get('used_bytes'))+' / '+quota)
        mode=meta.get('time_mode')
        expiry='نامحدود' if mode=='unlimited' else 'در انتظار' if mode=='on_hold' else _format_epoch(meta.get('expires_at')) if mode=='dated' else 'نامعلوم'
        lines.append('انقضا: '+(expiry or 'نامعلوم'))
        return lines
    enabled = account.get("enable")
    if enabled is not None:
        lines.append("وضعیت: " + ("فعال" if int(enabled) else "غیرفعال"))
    total_gb = account.get("total_gb")
    if type(total_gb) in (int, float) and total_gb > 0:
        lines.append(f"حجم خریداری‌شده: {total_gb:g} گیگابایت")
    elif total_gb is not None:
        lines.append("حجم خریداری‌شده: نامعلوم")
    expiry = account.get("expiry_time")
    human = _format_epoch(expiry)
    if human:
        lines.append(f"انقضا: {human} ({_remaining_days(expiry, now)})")
    elif expiry is not None:
        lines.append("انقضا: نامحدود" if type(expiry) is int and expiry == 0 else "انقضا: نامعلوم")
    return lines


def remember_parent(ctx, account_id, parent=None):
    """Navigation only. Never restore identity, grants or data from this cache."""
    store = ctx.get("user_data") if isinstance(ctx, Mapping) else None
    if not isinstance(store, dict):
        return parent
    history = store.setdefault("service_parents", {})
    key = tuple(ctx.get(k) for k in ("bot_id","actor_tg_id","chat_id","persona","message_id")) + (int(account_id),)
    if parent:
        history[key] = parent
        while len(history) > 32:
            history.pop(next(iter(history)))
    return history.get(key)


def carry_parent(ctx, account_id, sent):
    """Carry navigation only across a private media/text message boundary."""
    mid = getattr(sent, "message_id", None)
    if not account_id or not mid or not isinstance(ctx, Mapping):
        return
    parent = remember_parent(ctx, account_id)
    if parent:
        remember_parent(dict(ctx, message_id=mid), account_id, parent)


def require_current(ctx, account):
    from authorization_policy import current
    from registration_service import registration_tenant
    if ctx.get("chat_type") != "private" or ctx.get("chat_id") != _actor_id(ctx) or not ctx.get("bot_id"):
        raise AccountCardDenied("private account required")
    with database.get_db() as conn:
        current(conn, _actor_id(ctx), bot_id=ctx["bot_id"])
        tenant = registration_tenant(conn, ctx["bot_id"])
        if not database.account_in_tenant(account, tenant):
            raise AccountCardDenied("account tenant mismatch")
        row = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (account["id"],)).fetchone()
        if not row or any(row[k] != account.get(k) for k in (
                "panel_id","email","seller_key","owner_tg_id","rep_id","revision","acl_revision")):
            raise AccountCardDenied("account changed")


def shareable_service(ctx, aid):
    """Only an owner or current direct seller can export a private service message."""
    if not ctx or ctx.get("chat_type") != "private" or not aid:
        return False
    account = _load_account(aid)
    if not account or not access_service.authorize_account(ctx, aid, "view_config"):
        return False
    require_current(ctx, account)
    with database.get_db() as conn:
        return (account["owner_tg_id"] == _actor_id(ctx)
                or access_service._is_direct_seller(conn, account, _actor_id(ctx)))


def owned_purchase(conn, bot_id, aid, recipient):
    from paid_renewal_delivery import _purchase_account
    if not all(database._table_present(conn, t) for t in ("panel_operations", "payment_orders", "quotes")):
        return None
    linked = conn.execute(
        "SELECT p.account_id,p.panel_id,p.request_cipher,p.evidence_json,q.spec_json,o.* "
        "FROM panel_operations p JOIN payment_orders o ON p.order_id=o.order_id AND p.bot_id=o.bot_id "
        "JOIN quotes q ON q.quote_id=o.quote_id AND q.bot_id=o.bot_id WHERE o.bot_id=? AND "
        "o.purpose='vpn_buy' AND o.status='completed' AND p.kind='vpn_buy' AND "
        "p.state='succeeded' AND p.account_id=? LIMIT 2", (bot_id, aid),
    ).fetchall()
    if len(linked) == 1 and _purchase_account(conn, linked[0], linked[0], recipient) == aid:
        return linked[0]
    return None


def purchase_summary(record, *, initial=True):
    """Immutable terms and verified initial aggregate only. No per-inbound estimates."""
    import json
    from crypto_store import decrypt_secret
    spec = json.loads(record["spec_json"]).get("spec", {})
    plan = " ".join(str(spec.get("plan_name") or "نامعلوم").split())[:64]
    if not initial:
        return f"طرح خرید: {plan} · خرید: {_format_epoch(record['created_at']) or 'نامعلوم'}"
    envelope = json.loads(decrypt_secret(record["request_cipher"], "hstagent/columns/v1"))
    creation = envelope.get("request", {}).get("spec", {})
    end, duration = creation.get("expires_at"), creation.get("duration_seconds")
    start = end - duration if type(end) is int and type(duration) is int and duration > 0 else None
    total = spec.get("quota_bytes")
    used = json.loads(record["evidence_json"] or "{}").get("initial_used_bytes")
    unlimited = type(total) is int and total == 0
    quota = "نامحدود" if unlimited else _format_bytes(total)
    remaining = "نامحدود" if unlimited else "نامعلوم"
    if type(total) is int and total > 0 and type(used) is int and used >= 0:
        remaining = _format_bytes(max(0, total - used))
    terms = (f"طرح: {plan} · حجم خرید: {quota}\n"
             f"خرید: {_format_epoch(record['created_at']) or 'نامعلوم'} · شروع قراردادی: {_format_epoch(start) or 'نامعلوم'}")
    if creation.get("on_first_connect") and type(duration) is int and end == -duration:
        return (f"طرح: {plan} · حجم خرید: {quota}\n"
                f"خرید: {_format_epoch(record['created_at']) or 'نامعلوم'} · {duration // 86400} روز از اولین مصرف\n"
                f"بازخوانی اولیه پنل · مصرف: {_format_bytes(used)} · مانده: {remaining}")
    return (f"{terms}\nانقضای اولیه: {_format_epoch(end) or 'نامعلوم'}\n"
            f"بازخوانی اولیه پنل · مصرف: {_format_bytes(used)} · مانده: {remaining}")


SERVICE_FILTERS = {"active":"🟢 فعال", "critical":"🟠 بحرانی", "inactive":"🔴 غیرفعال", "any":"همه"}


def service_state(meta, stamp, revision, now, days, gb, ttl=300):
    if (not isinstance(meta, dict) or type(revision) is not int
            or type(meta.get("account_revision")) is not int or meta["account_revision"] != revision
            or type(stamp) is not int or not now-ttl <= stamp <= now):
        return "unknown"
    if meta.get("enabled") is False:
        return "inactive"
    mode, quota = meta.get("time_mode"), meta.get("quota_mode")
    if mode == "on_hold":
        return "waiting"
    end, total, used = meta.get("expires_at"), meta.get("quota_bytes"), meta.get("used_bytes")
    remaining = seconds = None
    if mode == "dated" and type(end) is int and end > 0:
        seconds = (end//1000 if end > 100000000000 else end) - now
        if seconds <= 0:
            return "inactive"
    if quota == "finite" and type(total) is int and total > 0 and type(used) is int and used >= 0:
        remaining = total-used
        if remaining <= 0:
            return "inactive"
    if (meta.get("enabled") is not True or days is None or gb is None
            or (seconds is None and (mode != "unlimited" or end is not None))
            or (remaining is None and (quota != "unlimited" or total is not None))):
        return "unknown"
    if ((seconds is not None and seconds <= days*86400)
            or (remaining is not None and remaining <= gb*1024**3)):
        return "critical"
    return "active"


def service_filter(accounts, selected, route):
    import json, time
    from notification_service import _setting
    now = int(time.time())
    states = {}
    with database.get_db() as conn:
        days, gb = (_setting(conn, "critical_audit_"+key) for key in ("days","gb"))
        from usage_monitor import telemetry_binding
        interval = _setting(conn, "watchdog_interval_sec")
        ttl = int(interval)+30 if interval and 1 <= interval <= 86400 else 300
        hints = {}
        for offset in range(0,len(accounts),400):
            ids = [a["id"] for a in accounts[offset:offset+400]]
            for aid, stamp, binding, payload in conn.execute(
                    "SELECT account_id,observed_at,binding,state_json FROM service_telemetry WHERE account_id IN ("
                    + ",".join("?" for _ in ids) + ")", ids):
                try:
                    hints[aid] = (json.loads(payload),stamp,binding)
                except (TypeError, ValueError):
                    continue
            for aid, stamp, payload in conn.execute(
                    "SELECT account_id,observed_at,state_json FROM account_sync_observations WHERE account_id IN ("
                    + ",".join("?" for _ in ids) + ")", ids):
                try:
                    states[aid] = (json.loads(payload),stamp)
                except (TypeError, ValueError):
                    continue
    result = []
    for a in accounts:
        meta, stamp = states.get(a["id"],(None,None))
        hint = hints.get(a["id"])
        if hint and hint[1] >= (stamp or 0) and "revision" in a:
            meta, stamp = hint[:2] if hint[2] == telemetry_binding(a) else (None,None)
        state = service_state(meta,stamp,a.get("revision"),now,days,gb,ttl)
        if selected in ("any", state) or (selected == "active" and state in ("unknown","waiting")):
            badge = {"unknown":"⚪ نامعلوم", "waiting":"🟡 در انتظار"}.get(state, SERVICE_FILTERS.get(state,"")[:1])
            result.append(dict(a, service_badge=badge))
    if route is None:
        return result, []
    controls = [button(("✓ " if key == selected else "")+title,route(key,1))
                for key,title in SERVICE_FILTERS.items()]
    return result, [controls[:2], controls[2:]]


def admin_accounts(ctx):
    from authorization_policy import current
    from registration_service import registration_tenant
    if (ctx.get("persona") != "admin" or not _is_root(ctx) or ctx.get("chat_type") != "private"
            or ctx.get("chat_id") != _actor_id(ctx) or not ctx.get("bot_id")):
        raise PermissionError("private root required")
    with database.get_db() as conn:
        current(conn, _actor_id(ctx), bot_id=ctx["bot_id"])
        if registration_tenant(conn, ctx["bot_id"]) is not None:
            raise PermissionError("primary bot required")
    return [a for a in access_service.list_visible_accounts(ctx)
            if "id" in a and database.account_in_tenant(a, None)]


def admin_services(ctx, selected, page):
    def route(key,n):
        return f"v52:adminsvc:{key}:{n}"
    accounts, rows = service_filter(admin_accounts(ctx),selected,route)
    pages = max(1,(len(accounts)+9)//10)
    page = min(page,pages)
    for account in accounts[(page-1)*10:page*10]:
        aid = account["id"]
        remember_parent(ctx,aid,route(selected,page))
        rows.append([button(f"{account['service_badge']} {account['account_code']}"[:36],f"v52:account:{aid}:summary")])
    nav = [button(label,route(selected,n)) for label,n in (("قبلی",page-1),("بعدی",page+1)) if 1<=n<=pages]
    if nav:
        rows.append(nav)
    rows.append([button("🔎 جستجوی سرویس",f"v52:svcq:a:{selected}:{page}"), reservation_button(ctx,"a_"+selected,page)])
    return render_page("فهرست سرویس‌ها",f"{len(accounts)} سرویس · صفحه {page} از {pages}",
                       persona="admin",rows=rows,parent_callback="admin:main")


async def send_service_list(query, ctx, accounts, lines, keyboard):
    import message_edit
    def transfer(sent):
        for account in accounts:
            carry_parent(ctx, account["id"], sent)
    await message_edit.render_page(query, text="\n".join(lines), parse_mode="Markdown",
                                   reply_markup=keyboard, on_sent=transfer)
    await query.answer()


def reservation_items(ctx, scope):
    from reservation_service import visible_pending
    scope = str(scope).partition("_")[0]
    if scope.isdigit():
        aid = int(scope)
        if not access_service.authorize_account(ctx, aid, "view_config"):
            raise AccountCardDenied("account denied")
        require_current(ctx, _load_account(aid))
    elif scope not in {"user": ("u",), "rep": ("personal","all","active","critical","r"),
                       "admin": ("a",)}.get(ctx["persona"], ()):
        raise PermissionError("reservation scope changed")
    items = (visible_pending(ctx, account_id=int(scope)) if scope.isdigit() else
             visible_pending(ctx, account_filter=scope) if scope in ('active', 'critical') else visible_pending(ctx))
    return [p for p in items if
            (str(p["account_id"]) == scope if scope.isdigit() else
             scope in ("a","r") or p["mine"] == (scope in ("u","personal")))]


def reservation_button(ctx, scope, origin=1):
    count = len(reservation_items(ctx, scope))
    return button(f"📦 بسته‌های رزرو ({count})", f"v52:rq:{scope}:{origin}:1")


def reservation_page(ctx, account_id, page, origin=1, rid=None):
    scope = str(account_id)
    packages = reservation_items(ctx, scope)
    page = min(page, max(1, (len(packages) + 7) // 8))
    prefix = f"v52:rq:{scope}:{origin}:"
    persona = ctx["persona"]
    if rid:
        pkg = next((p for p in packages if p["id"] == rid), None)
        if not pkg:
            raise PermissionError("رزرو در دسترس نیست.")
        start = "اولین مصرف" if pkg.get("delayed") else "تحویل"
        body = (f"{pkg['code']} · {pkg.get('name') or 'بسته'}\n{pkg['gb']:g} گیگ · {pkg['days']} روز"
                f" · آغاز از {start}\nدر انتظار فعال‌سازی")
        rows = []
        if pkg.get("cancel"):
            body += f"\n{pkg['amount']:,} تومان"
            rows.append([button("لغو بستهٔ رزرو", f"v52:cancelres:{rid}:{scope}:{origin}:{page}")])
        if persona == "admin" or (persona == "rep" and pkg["manage"]):
            for mode, title in (("force","بررسی فعال‌سازی"), ("cancel","لغو و عودت")):
                cb = f"{persona}:confirm_{mode}_res:{rid}:{pkg['code']}"
                if (mode == "force" or not pkg["order_id"]) and len(cb.encode()) <= 64 and ":" not in pkg["code"]:
                    rows.append([button(title, cb)])
        return render_page("📦 جزئیات رزرو", body, persona=persona, rows=rows, parent_callback=prefix+str(page))
    parent = (f"v52:account:{scope}" if scope.isdigit() else
              {"u":"user:services" if origin == 1 else f"user:services:{origin}","a":"admin:main","r":"rep:main"}.get(scope, f"rep:acc_list:{scope}:{origin}"))
    desk, _, selected = scope.partition("_")
    if selected:
        parent = (f"v52:adminsvc:{selected}:{origin}" if desk == "a" else f"user:services:{origin}:{selected}" if desk == "u" else
                  f"rep:acc_list:personal:{origin}:{selected}" if desk == "personal" else
                  f"rep:acc_list:{selected}:{origin}")
    rows, lines = [], []
    for p in packages[(page-1)*8:page*8]:
        kind = "شخصی" if p["mine"] else "مشتری"
        lines.append(f"{kind} · {str(p['code'])[:40]} · {str(p.get('name') or 'بسته')[:45]} · {p['gb']:g} گیگ / {p['days']} روز")
        rows.append([button(f"📦 {str(p['code'])[:20]} · {p['gb']:g} گیگ", prefix+f"{page}:{p['id']}")])
    nav = [button(label, prefix+str(n)) for label,n in (("قبلی",page-1),("بعدی",page+1))
           if n > 0 and (n-1)*8 < len(packages)]
    return render_page(f"📦 بسته‌های در انتظار ({len(packages)})", "\n".join(lines) or "رزروی در انتظار نیست.",
                       persona=persona, rows=rows+([nav] if nav else []), parent_callback=parent)


async def build_account_card(
    ctx: Any,
    account_id: int,
    *,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None = None,
    authorizer: Callable[[Any, int, str], bool] | None = None,
    now: int | None = None,
    parent_callback: str | None = None,
    access_view: bool = False,
    summary_reads: dict | None = None,
) -> AccountCard:
    """Read this account's own panel only; an unavailable read remains unknown.

    ``parent_callback`` is the surface the card was opened from. A drill-down from a
    360-degree profile passes that profile, so Back returns to the person the
    operator was working on. Without one the card offers the persona home: the
    previous default was ``v52:accounts:<persona>``, which was never registered in
    ``v52_router._CALLBACK_PATTERNS``, so every back press on this card resolved to
    no Route and surfaced the registry error page instead of navigating.
    """
    if isinstance(account_id, bool) or int(account_id) <= 0:
        raise ValueError("account_id must be positive")
    exact_id = int(account_id)
    authorize = authorizer or access_service.authorize_account
    if not authorize(ctx, exact_id, "view_config"):
        raise AccountCardDenied("actor cannot view this account")
    loader = account_loader or _load_account
    account = loader(exact_id)
    if not account:
        raise AccountCardError("account is unavailable")
    if account_loader is None:
        require_current(ctx, account)
    observed = int(time.time()) if now is None else int(now)
    if observed < 0:
        raise ValueError("now must be non-negative")

    status = "unavailable"
    client = None
    try:
        adapter = await _await(adapter_factory.resolve_account_adapter(exact_id))
        lookup = await _await(adapter.get_client(str(account.get("email", ""))))
        state = getattr(lookup, "state", "found" if lookup is not None else "unavailable")
        if state == "found":
            client = getattr(lookup, "client", lookup)
            ref = getattr(client, "ref", None)
            if client is None or (ref is not None and tuple(ref) != (exact_id,account.get("panel_id"),account.get("email"))):
                raise ValueError("lookup binding mismatch")
            status = "fresh"
        elif state == "not_found":
            status = "not_found"
        else:
            status = "unavailable"
    except Exception:
        # A failed panel lookup is not zero traffic, zero expiry or a financial failure.
        status = "unavailable"
        client = None

    if account_loader is None:
        require_current(ctx, account)
        if not authorize(ctx, exact_id, "view_config"):
            raise AccountCardDenied("access changed")
    if account_loader is None:
        from usage_monitor import record_read
        record_read(account, client, int(time.time()))
    if client is not None:
        seen_at = int(getattr(client, "observed_at", 0) or observed)
        enabled = getattr(client, "enabled", None)
        quota_mode = getattr(client, "quota_mode", "unknown")
        quota_bytes = getattr(client, "quota_bytes", None)
        used_bytes = getattr(client, "used_bytes", None)
        time_mode = getattr(client, "time_mode", "unknown")
        expires_at = getattr(client, "expires_at", None)
        subscription_id = getattr(client, "subscription_id", None)
        adapter_revision = getattr(client, "adapter_revision", "")
    else:
        seen_at, enabled, quota_mode, quota_bytes, used_bytes = observed, None, "unknown", None, None
        time_mode, expires_at, subscription_id, adapter_revision = "unknown", None, None, ""

    snapshot = {
        "account_id": exact_id, "status": status, "observed_at": seen_at,
        "enabled": enabled, "quota_mode": quota_mode, "quota_bytes": quota_bytes,
        "used_bytes": used_bytes, "time_mode": time_mode, "expires_at": expires_at,
        "subscription_present": bool(subscription_id),
        "adapter_revision": adapter_revision,
    }
    persona = "admin" if _is_root(ctx) else "rep" if isinstance(ctx, Mapping) and ctx.get("persona") == "rep" else "user"
    label = str(account.get("account_code") or "سرویس")
    if status == "fresh":
        enabled_label = "🟢 فعال" if enabled is True else "🔴 غیرفعال" if enabled is False else "⚪ نامعلوم"
        if type(expires_at) is int and time_mode in {"dated", "limited"} and expires_at <= observed:
            enabled_label = "منقضی"
        elif (quota_mode in {"finite", "limited"} and type(quota_bytes) is int and type(used_bytes) is int
              and used_bytes >= quota_bytes > 0):
            enabled_label = "اتمام حجم"
        elif time_mode == "on_hold" and enabled is True:
            enabled_label = "🟡 در انتظار اولین مصرف"
        quota_label = ("نامحدود" if quota_mode == "unlimited" else
                       _format_bytes(quota_bytes) if quota_mode in {"finite", "limited"} else "نامعلوم")
        used_label = _format_bytes(used_bytes)
        if time_mode == "unlimited":
            expiry_label = "نامحدود"
        elif time_mode == "on_hold":
            duration = getattr(client, "on_hold_expiry_ms", None)
            expiry_label = (f"{-duration // 86400000} روز از اولین مصرف"
                            if type(duration) is int and duration < 0 and duration % 86400000 == 0
                            else "در انتظار")
        elif time_mode not in {"dated", "limited"} or expires_at is None:
            expiry_label = "نامعلوم"
        else:
            human = _format_epoch(expires_at)
            expiry_label = (f"{human} ({_remaining_days(expires_at, observed)})"
                            if human else "نامعلوم")
        seen_label = _format_epoch(getattr(client, "observed_at", None)) or "زمان نامعلوم"
        remaining = "نامعلوم"
        if quota_mode == "unlimited":
            remaining = "نامحدود"
        elif (type(quota_bytes) is int and type(used_bytes) is int
              and quota_bytes >= 0 and used_bytes >= 0 and quota_mode in {"finite","limited"}):
            remaining = _format_bytes(max(0, quota_bytes-used_bytes))
        body = (f"وضعیت: {enabled_label}\nحجم: {quota_label} · مصرف: {used_label} · مانده: {remaining}\n"
                f"انقضا: {expiry_label}\nخوانش پنل: {seen_label} · تهران")
        last = getattr(client, "last_connected_at", None)
        if type(last) is int and 0 < last <= seen_at and _format_epoch(last):
            body += f"\nآخرین اتصال: {_format_epoch(last)} · تهران"
    elif status == "not_found":
        body = "این حساب در پنل متصل پیدا نشد؛ مقادیر مصرف و انقضا نامعلوم‌اند."
    else:
        # The production loader is the local ``accounts`` row, so when the panel is
        # silent the operator still gets the last figures the platform itself wrote.
        # A caller that injected its own loader is exercising the unavailable path on
        # purpose and must keep seeing the plain notice.
        cached = _cached_lines(account, observed) if account_loader is None else []
        if cached:
            body = ("بازخوانی پنل ممکن نشد؛ مصرف و ماندهٔ جاری نامعلوم‌اند. آخرین ثبت محلی:\n"
                    + "\n".join(cached))
        else:
            body = "دریافت اطلاعات از پنل ممکن نشد؛ مقادیر مصرف و انقضا نامعلوم‌اند."

    parent_callback = remember_parent(ctx, exact_id, parent_callback)
    from config_delivery_ui import config_rows, _matches_subscription
    card_callback = f"v52:account:{exact_id}"
    rows = [[button("🔗 لینک و QR اشتراک", f"v52:direct:{exact_id}"), config_rows(exact_id)[0][0]]]
    controls = []
    block = package = None
    if account_loader is None:
        from root_account_adjustment import connection_modes, CONNECTION
        from panel_adapters.xui_openapi import XUIOpenAPIAdapter
        with database.get_db() as conn:
            from reservation_service import pending
            package = pending(conn, account)
            if package and not reservation_items(ctx, exact_id):
                package = None
            if package:
                body += f"\n📦 رزرو در انتظار فعال‌سازی · {package['gb']:g} گیگ · {package['days']} روز"
            block = access_service.connection_block(conn, exact_id)
            if block:
                state = CONNECTION.get(block[0], "نتیجهٔ تغییر اتصال نامعلوم")
                body = f"محدودیت ثبت‌شده: {state} · برای پیگیری از پشتیبانی استفاده کنید.\n" + body
            if (status == "fresh" and isinstance(adapter, XUIOpenAPIAdapter)
                    and adapter.capabilities.supports("set_client_enabled")):
                try:
                    modes = connection_modes(conn, ctx, exact_id)
                except (PermissionError, ValueError):
                    modes = ()
                for mode in modes:
                    if enabled is (mode in ("pause", "suspend") and not block):
                        icon = {"pause": "⏸", "resume": "▶️", "suspend": "⛔", "lift": "🔓"}[mode]
                        controls.append([button(f"{icon} {CONNECTION[mode]}", f"v52:traffic:{exact_id}:{mode}")])
    rotate = authorize(ctx, exact_id, "rotate")
    if rotate and account_loader is None:
        from rotation_service import _binding, _require_scope, RotationError
        with database.get_db() as conn:
            try:
                _require_scope(conn, _binding(conn, exact_id), _actor_id(ctx), ctx["bot_id"])
            except RotationError:
                rotate = False
    if rotate:
        from account_actions_ui import _action_label
        controls[:0] = [
            [button("🔑 " + _action_label("rotate_connection_credentials"), f"v52:rotate:cred:{exact_id}")],
            [button("🔗 " + _action_label("rotate_subscription_url"), f"v52:rotate:sub:{exact_id}")],
        ]
    if _is_root(ctx) and not block:
        controls.append([button("📊 ترافیک", f"v52:traffic:{exact_id}"),
                         button("📅 زمان", f"v52:expiry:{exact_id}")])
    if authorize(ctx, exact_id, "renew"):
        rows.insert(0, [button("🔄 تمدید", f"v52:renew:{exact_id}"),
                     button("➕ افزایش حجم/زمان", f"v52:addon:{exact_id}")])
    rows.append([button("🎫 درخواست پشتیبانی برای این سرویس", f"v52:support:{exact_id}")])
    packages = [button(f"📦 بسته‌های رزرو ({int(bool(package))})", f"v52:account:reserved:{exact_id}:1")]
    if controls:
        packages.append(button("🔐 مدیریت دسترسی", f"v52:account:access:{exact_id}"))
    rows.insert(-1, packages)
    rows.append([button("🗂 پروفایل‌های تجمیعی", f"v52:sub:{exact_id}")])
    ref = None
    if account_loader is None and account.get("owner_tg_id") == _actor_id(ctx):
        from purchase_references import find, display
        with database.get_db() as conn:
            linked = owned_purchase(conn, ctx["bot_id"], exact_id, _actor_id(ctx))
            if linked:
                body += "\n" + purchase_summary(linked, initial=False)
                ref = find(conn, "S", linked["order_id"])
                if ref:
                    body += f"\nکد خرید: {display(ref)}"
    if account_loader is None and shareable_service(ctx, exact_id):
        from checkout_ui import reference_copy_row
        if _matches_subscription(exact_id, subscription_id):
            from sub_manager import get_subscription_url
            url = get_subscription_url(subscription_id, account_ref=account)
            if url and len(url.encode("utf-16-le")) <= 512:
                copy = reference_copy_row("📋 کپی لینک اشتراک", url)
                if copy:
                    rows.insert(1, copy)
    if access_view:
        rows = controls
        parent_callback = card_callback
        title = f"🔐 مدیریت دسترسی · {label}"
        if not controls:
            body += "\nدر وضعیت فعلی تغییری برای شما مجاز نیست."
    else:
        title = f"📱 سرویس {label}"
        rows[-1].append(button("🔄 تازه‌سازی", card_callback))
        body += "\nبرای اتصال، لینک اشتراک یا کانفیگ را در برنامه وارد کنید."
    from html import escape
    safe_body = escape(body, quote=False)
    if ref:
        safe_body = safe_body.replace(f"کد خرید: {display(ref)}", f"کد خرید: <code>{escape(ref)}</code>")
    page = render_page(title, body_html=safe_body, persona=persona, root=False,
                       parent_callback=parent_callback or f"v52:home:{persona}",
                       rows=rows)
    # Request-local only. Never put a panel result in the card or Telegram state.
    if summary_reads is not None and status == "fresh" and account_loader is None:
        summary_reads[exact_id] = (account, lookup)
    return AccountCard(exact_id, page.text, page.reply_markup, snapshot, status, seen_at)


async def refresh_account_card(
    ctx: Any,
    account_id: int,
    *,
    message: Any,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None = None,
    authorizer: Callable[[Any, int, str], bool] | None = None,
    now: int | None = None,
    parent_callback: str | None = None,
) -> dict[str, Any]:
    """Edit the same Telegram message; edit errors never mutate business state."""
    card = await build_account_card(
        ctx, account_id, adapter_factory=adapter_factory, account_loader=account_loader,
        authorizer=authorizer, now=now, parent_callback=parent_callback,
    )
    try:
        await _await(message.edit_text(
            card.text, reply_markup=card.reply_markup, parse_mode="HTML",
        ))
        return {**card.as_dict(), "edited": True, "render_error": None}
    except Exception:
        return {**card.as_dict(), "edited": False, "render_error": "telegram_edit_failed"}


__all__ = ["AccountCard", "AccountCardError", "AccountCardDenied",
           "build_account_card", "refresh_account_card"]
