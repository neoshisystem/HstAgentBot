"""Freeze a new VPN sale and reserve capacity from a fresh panel observation."""
from __future__ import annotations

import time

import database
from capacity_service import CapacityFull, CapacityUnavailable
from eligibility_service import can_sell_new
from operation_service import _atomic
from order_service import create_order
from panel_provisioning_service import GIB, resolve_inbound_ids
from pricing_service import price_chain
from quote_service import _bot_context, create_quote, load_quote_for_actor


XUI_TYPES = {"3x-ui", "3xui", "xui"}
UUID_PROTOCOLS = {"vless", "vmess"}


def eligible_inbounds(inbounds):
    return {row["id"] for row in inbounds if row["enable"] and row["protocol"] in UUID_PROTOCOLS}


def _scope(conn, actor_id, bot_id, plan_code, panel_id=None):
    bot = _bot_context(conn, bot_id)
    user = conn.execute("SELECT role,rep_id,tier,is_blocked FROM bot_users WHERE telegram_id=?",
                        (actor_id,)).fetchone()
    plan = conn.execute("SELECT * FROM pricing_plans WHERE plan_code=? AND is_active=1",
                        (plan_code,)).fetchone()
    if user is None or user["is_blocked"] or plan is None:
        raise ValueError("این تعرفه برای کاربر در دسترس نیست.")
    is_rep = user["role"] in {"rep", "representative", "reseller"}
    if not plan["for_reps" if is_rep else "for_end_users"]:
        raise ValueError("این تعرفه برای نقش کاربر در دسترس نیست.")
    panels = conn.execute(
        "SELECT * FROM panels WHERE is_hidden=0 AND (? IS NULL OR id=?) "
        "ORDER BY is_default DESC,id", (panel_id, panel_id),
    )
    choices = [dict(panel) for panel in panels
               if panel["panel_type"].lower().replace("_", "-") in XUI_TYPES
               and panel["username_strategy"] not in {"pool_preallocated", "custom_username"}
               and can_sell_new(conn, panel_id=panel["id"], plan_code=plan_code,
                                actor_type="rep" if is_rep else "end_user",
                                rep_id=user["rep_id"], actor_tier=user["tier"],
                                is_root=actor_id == database.ADMIN_TELEGRAM_ID)]
    if not choices:
        raise ValueError("برای این تعرفه پنل فروش فعالی وجود ندارد.")
    buyer = {"buyer_rep_id": user["rep_id"]} if is_rep else {"buyer_tg_id": actor_id}
    return bot, plan, choices, buyer


def _allocated_count(conn, panel_id):
    return conn.execute(
        "SELECT COUNT(*) FROM capacity_reservations WHERE panel_id=? AND state='allocated'", (panel_id,),
    ).fetchone()[0]


async def _observe(panel_id):
    adapter = database._get_panel_adapter(panel_id)
    observed_at = int(time.time())
    clients = await adapter.list_clients()
    visible = set()
    for client in clients:
        if client.ref[1] != panel_id or client.time_mode == "unknown" or client.enabled is None:
            raise CapacityUnavailable("وضعیت ظرفیت پنل قابل تأیید نیست.")
        if client.time_mode == "on_hold" or (client.enabled and (
            client.time_mode == "unlimited" or client.expires_at > observed_at
        )):
            visible.add(client.ref[2].casefold())
    return visible, observed_at, eligible_inbounds(await adapter.list_inbounds())


def _effective_panel_count(conn, panel_id, visible):
    # An unfinished create can already be visible. Its unbound active reservation
    # is still counted by reserve_capacity, so remove only that matching client.
    inflight = conn.execute(
        "SELECT a.email FROM capacity_reservations c JOIN panel_operations p ON p.order_id=c.order_id "
        "JOIN accounts a ON a.id=p.account_id AND a.panel_id=c.panel_id "
        "WHERE c.panel_id=? AND c.state='active' AND c.account_id IS NULL AND p.kind='vpn_buy' "
        "AND p.state IN ('prepared','dispatching','needs_reconciliation')", (panel_id,),
    )
    return len(visible - {row["email"].casefold() for row in inflight})


def catalogue(ctx):
    """List eligible plan/panel choices using this bot seller's exact price chain."""
    from ui_v52 import button
    lines, rows = [], []
    with database.get_db() as conn:
        for row in conn.execute("SELECT plan_code FROM pricing_plans WHERE is_active=1 ORDER BY plan_code").fetchall():
            try:
                bot, plan, panels, buyer = _scope(conn, ctx["actor_tg_id"], ctx["bot_id"], row[0])
                chain = price_chain(conn, plan_code=row[0], seller_key=bot["merchant_key"], now=int(time.time()), **buyer)
            except ValueError:
                continue
            for panel in panels:
                label = f"{plan['name']} — {panel['name']} — {chain['amount_toman']:,} تومان"
                callback = f"v52:buy:{row[0]}:{panel['id']}"
                if len(callback.encode()) > 64:
                    continue
                lines.append(label)
                rows.append([button(label, callback)])
    return lines, rows


async def quote(ctx, plan_code, *, panel_id=None):
    actor_id, bot_id = ctx["actor_tg_id"], ctx["bot_id"]
    with database.get_db() as conn:
        _, _, choices, _ = _scope(conn, actor_id, bot_id, plan_code, panel_id)
    for panel in choices:
        panel_id = panel["id"]
        try:
            visible, _, enabled = await _observe(panel_id)
        except (ValueError, RuntimeError):
            continue
        inbound_ids = resolve_inbound_ids(panel) or tuple(sorted(enabled)[:1])
        if not inbound_ids or not set(inbound_ids) <= enabled:
            continue
        with database.get_db() as conn, _atomic(conn):
            bot, plan, (current,), buyer = _scope(conn, actor_id, bot_id, plan_code, panel_id)
            if current["revision"] != panel["revision"]:
                continue
            inflight = conn.execute(
                "SELECT COUNT(*) FROM capacity_reservations WHERE panel_id=? AND state='active' AND account_id IS NULL",
                (panel_id,),
            ).fetchone()[0]
            if current["max_clients"] and _effective_panel_count(conn, panel_id, visible) + inflight >= current["max_clients"]:
                continue
            now = int(time.time())
            quota_bytes, duration = int(plan["gb"] * GIB), plan["days"] * 86400
            if not 0 <= quota_bytes <= 2**63 - 1 or not 0 < duration <= 253402300799 - now:
                raise ValueError("حجم یا مدت تعرفه معتبر نیست.")
            chain = price_chain(conn, plan_code=plan_code, seller_key=bot["merchant_key"], now=now, **buyer)
            return create_quote(
                conn, actor_tg_id=actor_id, bot_id=bot_id, merchant_key=bot["merchant_key"],
                purpose="vpn_buy", amount_toman=chain["amount_toman"], price_edges=chain["price_edges"],
                plan_code=plan_code, panel_id=panel_id, now=now,
                spec={"plan_code": plan_code, "panel_id": panel_id, "panel_revision": panel["revision"],
                      "panel_name": panel["name"],
                      "quota_bytes": quota_bytes, "duration_seconds": duration, "inbound_ids": list(inbound_ids)},
            )
    raise CapacityUnavailable("ظرفیت یا ورودی قابل فروش برای این تعرفه تأیید نشد.")


async def create_sale_order(ctx, quote_id, *, payment_rail="card_to_card", finalize=None):
    actor_id, bot_id = ctx["actor_tg_id"], ctx["bot_id"]
    with database.get_db() as conn:
        frozen = load_quote_for_actor(conn, quote_id, actor_id, bot_id, now=int(time.time()))
        panel_id, plan_code = frozen["panel_id"], frozen["plan_code"]
        if (frozen["purpose"] != "vpn_buy" or panel_id is None
                or panel_id != frozen["spec"].get("panel_id") or plan_code != frozen["spec"].get("plan_code")):
            raise ValueError("پیش‌نمایش خرید به پنل مقید نشده است. دوباره پیش‌نمایش بگیرید.")
        allocated = _allocated_count(conn, panel_id)
    visible, observed_at, enabled = await _observe(panel_id)
    with database.get_db() as conn, _atomic(conn):
        now = int(time.time())
        _, _, (panel,), _ = _scope(conn, actor_id, bot_id, plan_code, panel_id)
        if (panel["revision"] != frozen["spec"].get("panel_revision")
                or not set(frozen["spec"]["inbound_ids"]) <= enabled):
            raise CapacityUnavailable("پنل یا ورودی خرید تغییر کرده است. دوباره پیش‌نمایش بگیرید.")
        if _allocated_count(conn, panel_id) != allocated:
            raise CapacityUnavailable("ظرفیت هنگام بررسی تغییر کرد. دوباره تلاش کنید.")
        try:
            order = create_order(
                conn, quote_id=quote_id, actor_tg_id=actor_id, bot_id=bot_id, payment_rail=payment_rail,
                now=now, capacity_snapshot_count=_effective_panel_count(conn, panel_id, visible),
                capacity_snapshot_at=observed_at,
            )
            return finalize(conn, order, now) if finalize is not None else order
        except CapacityFull as exc:
            raise CapacityUnavailable("ظرفیت فروش این پنل تکمیل شده است.") from exc
