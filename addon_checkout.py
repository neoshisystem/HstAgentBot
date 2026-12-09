"""Build an immutable paid add-on preview from the account's live panel state."""
from __future__ import annotations

import time

import database
from access_service import _actor, _authorize_row
from eligibility_service import can_renew_existing
from operation_service import _atomic
from order_payment import wallet_edge
from quote_service import _bot_context, create_quote
from renewal_calculator import calculate_addon


_FIELDS = ("quota_mode", "quota_bytes", "used_bytes", "time_mode", "expires_at", "enabled")
_GIB = 1024**3
_MAX_SQLITE_INT = 2**63 - 1
_MAX_EPOCH = 253402300799


def _scope(conn, ctx, account_id):
    account = conn.execute(
        "SELECT a.*,p.revision AS panel_revision,p.panel_type,p.allow_addons,"
        "p.extra_gib_user_price,p.extra_gib_rep_price,p.extra_day_user_price,p.extra_day_rep_price "
        "FROM accounts a JOIN panels p ON p.id=a.panel_id WHERE a.id=? AND a.deleted_at IS NULL",
        (account_id,),
    ).fetchone()
    bot = _bot_context(conn, ctx["bot_id"])
    user = conn.execute(
        "SELECT role,rep_id,tier,is_blocked FROM bot_users WHERE telegram_id=?", (ctx["actor_tg_id"],),
    ).fetchone()
    if (account is None or user is None or user["is_blocked"] or not account["enable"]
            or account["seller_key"] != bot["merchant_key"] or not account["allow_addons"]
            or account["panel_type"].lower().replace("_", "-") not in {"3x-ui", "3xui", "xui"}):
        raise PermissionError("افزونه برای این حساب و بات در دسترس نیست.")
    actor = _actor({"actor_tg_id": ctx["actor_tg_id"], "rep_id": user["rep_id"]})
    rep = user["role"] in {"rep", "representative", "reseller"}
    if not _authorize_row(conn, actor, account, "renew") or not can_renew_existing(
        conn, panel_id=account["panel_id"], actor_type="rep" if rep else "end_user",
        rep_id=user["rep_id"], actor_tier=user["tier"], is_root=actor["root"],
    ):
        raise PermissionError("اختیار خرید افزونهٔ این حساب وجود ندارد.")
    return account, "rep" if rep else "user"


async def read_account(ctx, account_id):
    with database.get_db() as conn:
        account, _ = _scope(conn, ctx, account_id)
    adapter = database._get_panel_adapter(account["panel_id"])
    if not adapter.capabilities.supports("add_traffic_and_days"):
        raise ValueError("پنل قابلیت افزونه را ندارد.")
    result = await adapter.get_client(account["email"])
    client = result.client
    if (result.state != "found" or client.ref[:2] != (account_id, account["panel_id"])
            or client.ref[2].casefold() != account["email"].casefold()
            or client.used_bytes is None or type(client.enabled) is not bool
            or not client.subscription_id or not client.credential_revision):
        raise ValueError("وضعیت حساب از پنل قابل تأیید نیست.")
    return account, client


def available_kinds(client, now):
    kinds = []
    if client.quota_mode == "finite" and client.time_mode != "unknown":
        kinds.append("gib")
    if client.time_mode == "dated" and client.expires_at > now and client.quota_mode != "unknown":
        kinds.append("day")
    return kinds


async def quote(ctx, account_id, kind, quantity):
    if kind not in {"gib", "day"} or type(quantity) is not int or quantity <= 0:
        raise ValueError("مقدار افزونه باید یک عدد صحیح مثبت باشد.")
    previous, client = await read_account(ctx, account_id)
    now = int(time.time())
    if kind not in available_kinds(client, now):
        raise ValueError("این افزونه با وضعیت فعلی حساب سازگار نیست.")
    add_bytes = quantity * _GIB if kind == "gib" else 0
    add_days = quantity if kind == "day" else 0
    before = {key: getattr(client, key) for key in _FIELDS}
    fields = _FIELDS
    if client.time_mode == "on_hold":
        fields += ("on_hold_expiry_ms",)
        before["on_hold_expiry_ms"] = client.on_hold_expiry_ms
    calculated = calculate_addon(before, add_bytes=add_bytes, add_days=add_days, now=now)
    calculated["on_hold_expiry_ms"] = before.get("on_hold_expiry_ms")
    after = {key: calculated[key] for key in fields}
    if (after["quota_bytes"] or 0) > _MAX_SQLITE_INT or (after["expires_at"] or 0) > _MAX_EPOCH:
        raise ValueError("مقدار افزونه از محدودهٔ قابل ثبت بیشتر است.")
    with database.get_db() as conn, _atomic(conn):
        account, audience = _scope(conn, ctx, account_id)
        binding = ("panel_id", "panel_revision", "revision", "acl_revision", "email", "seller_key")
        if any(account[key] != previous[key] for key in binding):
            raise ValueError("حساب یا تنظیمات پنل تغییر کرده است. دوباره بررسی کنید.")
        unit_price = account[f"extra_{kind}_{audience}_price"]
        amount = unit_price * quantity
        if not 0 < amount <= _MAX_SQLITE_INT:
            raise ValueError("قیمت افزونه معتبر نیست.")
        return create_quote(
            conn, actor_tg_id=ctx["actor_tg_id"], bot_id=ctx["bot_id"], merchant_key=account["seller_key"],
            purpose="vpn_addon", amount_toman=amount, account_id=account_id, panel_id=account["panel_id"],
            spec={"purpose": "vpn_addon", "before": before, "after": after, "add_bytes": add_bytes,
                  "add_days": add_days, "account_revision": account["revision"], "acl_revision": account["acl_revision"],
                  "panel_revision": account["panel_revision"]},
            price_edges=[wallet_edge(account["seller_key"], ctx["actor_tg_id"], amount)], now=now,
        )
