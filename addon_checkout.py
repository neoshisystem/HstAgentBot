"""Build an immutable paid add-on preview from the account's live panel state."""
from __future__ import annotations

import time

import database
from access_service import _actor, _authorize_row
from eligibility_service import can_renew_existing
from operation_service import _atomic
from identity_service import active_rep_membership
from pricing_service import PricingError, amount_chain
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
    # CP0166 SVC-06: rep authority/tier from the active membership row only.
    membership = active_rep_membership(conn, ctx["actor_tg_id"])
    persona = str(ctx.get("persona") or "").strip().lower()
    rep = bool(membership) and persona not in {"user", "end_user", "customer"}
    actor = _actor({"actor_tg_id": ctx["actor_tg_id"],
                    "rep_id": membership["rep_id"] if membership else None})
    if not _authorize_row(conn, actor, account, "renew") or not can_renew_existing(
        conn, panel_id=account["panel_id"], actor_type="rep" if rep else "end_user",
        rep_id=membership["rep_id"] if rep else user["rep_id"],
        actor_tier=membership["tier"] if rep else user["tier"], is_root=actor["root"],
    ):
        raise PermissionError("اختیار خرید افزونهٔ این حساب وجود ندارد.")
    # The payer buys as a rep only for their own account; renewing a
    # customer's account is a customer-price sale by the seller with the
    # full upstream chain (SVC-45).
    own_account = account["owner_tg_id"] == ctx["actor_tg_id"]
    audience = "rep" if rep and own_account else "user"
    return account, audience, membership


async def read_account(ctx, account_id):
    with database.get_db() as conn:
        account, _, _ = _scope(conn, ctx, account_id)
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
    """One-dimensional addons only when the other dimension is usable.

    CP0166 SVC-58 fail-closed: GiB on an expired account and days on a
    quota-exhausted account are not sold alone; both dimensions exhausted
    needs a combined renewal, so no kind is offered.
    """
    time_usable = (
        client.time_mode in {"unlimited", "on_hold"}
        or (client.time_mode == "dated" and client.expires_at is not None
            and client.expires_at > now)
    )
    quota_usable = (
        client.quota_mode == "unlimited"
        or (client.quota_mode == "finite" and client.quota_bytes is not None
            and (client.used_bytes or 0) < client.quota_bytes)
    )
    kinds = []
    if client.quota_mode == "finite" and time_usable:
        kinds.append("gib")
    if (client.time_mode == "dated" and client.expires_at is not None
            and client.expires_at > now and quota_usable):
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
        account, audience, membership = _scope(conn, ctx, account_id)
        binding = ("panel_id", "panel_revision", "revision", "acl_revision", "email", "seller_key")
        if any(account[key] != previous[key] for key in binding):
            raise ValueError("حساب یا تنظیمات پنل تغییر کرده است. دوباره بررسی کنید.")
        rep_base = int(account[f"extra_{kind}_rep_price"] or 0) * quantity
        user_base = int(account[f"extra_{kind}_user_price"] or 0) * quantity
        try:
            if audience == "rep":
                chain = amount_chain(
                    conn, seller_key=membership["seller_key"],
                    buyer_rep_id=membership["rep_id"],
                    rep_base_toman=rep_base, user_base_toman=user_base)
            else:
                chain = amount_chain(
                    conn, seller_key=account["seller_key"],
                    buyer_tg_id=ctx["actor_tg_id"],
                    rep_base_toman=rep_base, user_base_toman=user_base)
        except PricingError as exc:
            raise ValueError(f"قیمت افزونه معتبر نیست: {exc}") from exc
        amount = chain["amount_toman"]
        if not 0 < amount <= _MAX_SQLITE_INT:
            raise ValueError("قیمت افزونه معتبر نیست.")
        return create_quote(
            conn, actor_tg_id=ctx["actor_tg_id"], bot_id=ctx["bot_id"], merchant_key=account["seller_key"],
            purpose="vpn_addon", amount_toman=amount, account_id=account_id, panel_id=account["panel_id"],
            spec={"purpose": "vpn_addon", "before": before, "after": after, "add_bytes": add_bytes,
                  "add_days": add_days, "account_revision": account["revision"], "acl_revision": account["acl_revision"],
                  "panel_revision": account["panel_revision"], "seller_key": chain["seller_key"],
                  "owner_tg_id": account["owner_tg_id"]},
            price_edges=chain["price_edges"], now=now,
        )
