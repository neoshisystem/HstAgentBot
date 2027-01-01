"""Freeze a new VPN sale and reserve capacity from a fresh panel observation."""
from __future__ import annotations

import time

import database
from capacity_service import CapacityFull, CapacityUnavailable
from eligibility_service import can_sell_new, sale_decision
from operation_service import _atomic
from order_service import create_order
from panel_provisioning_service import GIB, resolve_inbound_ids
from identity_service import _configured_root_id, active_rep_membership
from pricing_service import price_chain
from quote_service import _bot_context, create_quote, load_quote_for_actor


XUI_TYPES = {"3x-ui", "3xui", "xui"}
UUID_PROTOCOLS = {"vless", "vmess"}


class StockFulfilmentOnly(ValueError):
    """A sale requires its existing stock/manual workflow."""


_ROOT_PERSONAL_GUIDANCE = (
    "این میزکار شخصی مدیر است. صدور برای مشتری به عضویت و رابطهٔ مالی معتبر نمایندگی نیاز دارد. "
    "مسیر صدور جدید برای مصرف شخصی مدیر هنوز در دسترس نیست."
)


def _is_root_personal_membership(conn, actor_id, membership):
    return bool(membership and actor_id == _configured_root_id() and conn.execute(
        "SELECT 1 FROM representatives WHERE id=? AND rep_code='root_admin_rep'",
        (membership["rep_id"],),
    ).fetchone())


def eligible_inbounds(inbounds):
    return {row["id"] for row in inbounds if row["enable"] and row["protocol"] in UUID_PROTOCOLS}


def issuance_representative(conn, actor_id, bot_id):
    """Resolve an active representative in the primary or their own bot."""
    from authorization_policy import current

    current(conn, actor_id, bot_id=bot_id)
    member = active_rep_membership(conn, actor_id)
    bot = _bot_context(conn, bot_id)
    if (not member or _is_root_personal_membership(conn, actor_id, member)
            or bot["merchant_key"] not in {"root", f"rep:{member['rep_id']}"}):
        raise PermissionError("صدور برای مشتری در این میزکار مجاز نیست.")
    return member


def assigned_customer(conn, actor_id, bot_id, owner_id):
    from authorization_policy import current

    member = issuance_representative(conn, actor_id, bot_id)
    current(conn, owner_id, bot_id=bot_id)
    owner = conn.execute(
        "SELECT full_name FROM bot_users WHERE telegram_id=? AND is_blocked=0 "
        "AND registration_status='approved' AND assigned_rep_id=? AND telegram_id<>?",
        (owner_id, member["rep_id"], actor_id),
    ).fetchone()
    if owner is None:
        raise PermissionError("مشتری تأییدشده در دامنهٔ شما در دسترس نیست.")
    name = " ".join(str(owner[0] or "").split())[:22] or "مشتری"
    return member, f"{name} · {str(owner_id)[-4:]}"


def issuance_customers(ctx, *, after=0):
    from telegram_identity import has_lineage
    from ui_v52 import button, render_page

    actor, bot = ctx["actor_tg_id"], ctx["bot_id"]
    with database.get_db() as conn:
        member = issuance_representative(conn, actor, bot)
        # Seek pagination limits disclosure and does not expose other tenants' users.
        lineage = ("AND NOT EXISTS (SELECT 1 FROM telegram_identity_transfers t "
                   "WHERE t.old_tg_id=u.telegram_id) ") if has_lineage(conn) else ""
        customers = conn.execute(
            "SELECT telegram_id FROM bot_users u WHERE assigned_rep_id=? "
            "AND registration_status='approved' AND is_blocked=0 AND telegram_id<>? "
            "AND telegram_id>? " + lineage + "ORDER BY telegram_id LIMIT 9",
            (member["rep_id"], actor, after),
        ).fetchall()
        rows = []
        for index, record in enumerate(customers[:8], 1):
            owner_id = record["telegram_id"]
            try:
                _, name = assigned_customer(conn, actor, bot, owner_id)
            except PermissionError:
                continue
            rows.append([button(f"{index}. {name}", f"v52:riss:{owner_id}:1:{after}")])
    if len(customers) > 8:
        rows.append([button("صفحهٔ بعد", f"v52:ri:{customers[7]['telegram_id']}")])
    if after:
        rows.append([button("صفحهٔ نخست", "v52:ri")])
    return render_page("صدور برای مشتری", "مشتری منتسب را انتخاب کنید." if rows else
                       "مشتری تأییدشده‌ای در این محدوده نیست.",
                       persona="rep", rows=rows, parent_callback="v52:home:rep")


def _scope(conn, actor_id, bot_id, plan_code, panel_id=None, *, persona=None, owner_tg_id=None):
    """Resolve buyer/seller for a new sale (CP0166 SVC-03/04/06/07).

    A representative buyer is established only by the unique active
    ``representatives.telegram_id`` membership; ``bot_users.role/rep_id/tier``
    projections never grant rep pricing.  The seller of a rep purchase is
    the buyer's direct parent (root or parent rep), not the bot merchant, so
    level-2/3 reps can buy in the primary bot and in their own dedicated bot.
    A customer purchase keeps the bot merchant as seller.  ``owner_tg_id``
    may name an assigned customer of the buying rep; the account owner is
    then the customer while the payer/seller chain stays the rep's.
    """
    bot = _bot_context(conn, bot_id)
    user = conn.execute("SELECT role,rep_id,tier,is_blocked FROM bot_users WHERE telegram_id=?",
                        (actor_id,)).fetchone()
    plan = conn.execute("SELECT * FROM pricing_plans WHERE plan_code=? AND is_active=1",
                        (plan_code,)).fetchone()
    if user is None or user["is_blocked"] or plan is None:
        raise ValueError("این تعرفه برای کاربر در دسترس نیست.")
    membership = active_rep_membership(conn, actor_id)
    persona = str(persona or "").strip().lower()
    if owner_tg_id is not None and int(owner_tg_id) != int(actor_id):
        if persona not in {"rep", "representative", "reseller"}:
            raise PermissionError("صدور برای مشتری فقط از میزکار نماینده مجاز است.")
        membership, _ = assigned_customer(conn, actor_id, bot_id, int(owner_tg_id))
        is_rep = True
    elif persona in {"rep", "representative", "reseller"}:
        if membership is None:
            raise ValueError("عضویت فعال نمایندگی برای این حساب تأیید نشد.")
        is_rep = True
    elif persona in {"user", "end_user", "customer"}:
        is_rep = False
    else:
        # Legacy callers without a persona: a rep buying in the primary bot,
        # their parent's bot, or their own dedicated bot is a rep purchase;
        # in any other seller bot they are that seller's customer.
        is_rep = bool(membership) and bot["merchant_key"] in {
            "root", membership["seller_key"], f"rep:{membership['rep_id']}"}
    if not plan["for_reps" if is_rep else "for_end_users"]:
        raise ValueError("این تعرفه برای نقش کاربر در دسترس نیست.")
    if is_rep:
        if _is_root_personal_membership(conn, actor_id, membership):
            raise ValueError(_ROOT_PERSONAL_GUIDANCE)
        buyer = {"buyer_rep_id": membership["rep_id"]}
        seller_key = membership["seller_key"]
        eligibility_rep_id, actor_tier = membership["rep_id"], membership["tier"]
    else:
        buyer = {"buyer_tg_id": actor_id}
        seller_key = bot["merchant_key"]
        eligibility_rep_id, actor_tier = user["rep_id"], user["tier"]
    panels = conn.execute(
        "SELECT * FROM panels WHERE is_hidden=0 AND (? IS NULL OR id=?) "
        "ORDER BY is_default DESC,id", (panel_id, panel_id),
    )
    choices = []
    stock_only = False
    for panel in panels:
        decision = sale_decision(
            conn, panel_id=panel["id"], plan_code=plan_code,
            actor_type="rep" if is_rep else "end_user",
            rep_id=eligibility_rep_id, actor_tier=actor_tier,
            is_root=actor_id == database.ADMIN_TELEGRAM_ID)
        # Checkout mints a fresh client; manual/pool stock sells through
        # its own preserved flow and is not mintable here (SVC-29/35).
        if decision["sellable"]:
            if decision.get("mintable"):
                choices.append(dict(panel))
            else:
                stock_only = True
    if not choices and stock_only:
        raise StockFulfilmentOnly("این تعرفه به موجودی پیش‌تخصیص‌یافته یا تحویل دستی نیاز دارد. برای تهیه از پشتیبانی پیگیری کنید.")
    if not choices:
        raise ValueError("برای این تعرفه پنل فروش فعالی وجود ندارد.")
    scope = {"is_rep": is_rep, "seller_key": seller_key,
             "buyer_rep_id": membership["rep_id"] if is_rep else None,
             "owner_tg_id": int(owner_tg_id) if owner_tg_id is not None else int(actor_id)}
    return bot, plan, choices, buyer, scope


def _allocated_count(conn, panel_id):
    return conn.execute(
        "SELECT COUNT(*) FROM capacity_reservations WHERE panel_id=? AND state='allocated'", (panel_id,),
    ).fetchone()[0]


async def _observe(panel_id, *, count_required=True, protocols=None, labels=None):
    adapter = database._get_panel_adapter(panel_id)
    observed_at = int(time.time())
    clients = await adapter.list_clients() if count_required else ()
    visible = set() if count_required else None
    for client in clients:
        if client.ref[1] != panel_id or client.time_mode == "unknown" or client.enabled is None:
            raise CapacityUnavailable("وضعیت ظرفیت پنل قابل تأیید نیست.")
        if client.time_mode == "on_hold" or (client.enabled and (
            client.time_mode == "unlimited" or client.expires_at > observed_at
        )):
            visible.add(client.ref[2].casefold())
    inbounds = await adapter.list_inbounds()
    enabled = eligible_inbounds(inbounds)
    if protocols is not None:
        for row in inbounds:
            if row["id"] in enabled:
                protocols.setdefault(row["id"], set()).add(row["protocol"])
    if labels is not None:
        unique_ids = set()
        for row in inbounds:
            inbound_id = row["id"]
            if inbound_id not in enabled:
                continue
            if inbound_id in unique_ids:
                labels.pop(str(inbound_id), None)
                continue
            unique_ids.add(inbound_id)
            name = " ".join(str(row.get("remark") or "").split())[:48]
            port = row.get("port")
            labels[str(inbound_id)] = {"name": name,
                                       "port": port if type(port) is int and 0 < port <= 65535 else None}
    return visible, observed_at, enabled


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


def catalogue(ctx, *, page=1, page_size=8, query=None, owner_tg_id=None, after=0, issue_button=None):
    """Paginated/searchable eligible plan/panel choices (SVC-35).

    Ordering is category, then plan sort_order, then code. Sold-out/paused
    plans are visible without a buy button; hidden plans never appear.
    Root/admin sees the exclusion reason instead of a silent omission.
    """
    from ui_v52 import button
    page = max(1, int(page or 1)); page_size = max(1, min(int(page_size or 8), 20))
    needle = str(query or "").strip().casefold()
    is_admin = str(ctx.get("persona") or "") == "admin"
    entries = []  # (sort_key, line, callback_or_None)
    option_labels = {}
    with database.get_db() as conn:
        actor_id = ctx.get("actor_tg_id")
        if (ctx.get("persona") == "rep" and actor_id == _configured_root_id()
                and ctx.get("chat_type") == "private" and ctx.get("chat_id") == actor_id
                and _is_root_personal_membership(conn, actor_id, active_rep_membership(conn, actor_id))):
            return [_ROOT_PERSONAL_GUIDANCE], []
        if owner_tg_id is not None:
            assigned_customer(conn, actor_id, ctx["bot_id"], owner_tg_id)
        categories = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_categories'").fetchone():
            categories = {str(r[0]): (int(r[1] or 0), str(r[2] or "")) for r in conn.execute(
                "SELECT category_key,sort_order,title_fa FROM plan_categories")}
        plans = conn.execute("SELECT * FROM pricing_plans WHERE is_active=1").fetchall()
        def plan_sort(plan):
            cat = categories.get(str(plan["category_key"] or ""), (0, "")) if "category_key" in plan.keys() else (0, "")
            return (cat[0], int(plan["sort_order"] or 0) if "sort_order" in plan.keys() else 0, str(plan["plan_code"]))
        for plan in sorted(plans, key=plan_sort):
            code = str(plan["plan_code"])
            cat_title = categories.get(str(plan["category_key"] or ""), (0, ""))[1] if "category_key" in plan.keys() else ""
            volume = "نامحدود" if not float(plan["gb"]) else f"{float(plan['gb']):g} گیگابایت"
            base_label = f"{plan['name']} — {volume} / {int(plan['days'])} روز"
            if cat_title:
                base_label = f"[{cat_title}] " + base_label
            status = str(plan["sale_status"] or "active").strip().lower() if "sale_status" in plan.keys() else "active"
            if status == "hidden":
                continue
            if status in {"sold_out", "paused"}:
                label = base_label + " — ناموجود" if status == "sold_out" else base_label + " — فروش متوقف"
                if not needle or needle in label.casefold() or needle in code.casefold():
                    entries.append((plan_sort(plan), label, None))
                continue
            try:
                bot, plan2, panels, buyer, scope = _scope(conn, ctx["actor_tg_id"], ctx["bot_id"], code,
                                                        persona=ctx.get("persona"), owner_tg_id=owner_tg_id)
                chain = price_chain(conn, plan_code=code, seller_key=scope["seller_key"], now=int(time.time()), **buyer)
            except ValueError as exc:
                if is_admin or isinstance(exc, StockFulfilmentOnly):
                    label = f"{base_label} — {exc}"
                    if not needle or needle in label.casefold() or needle in code.casefold():
                        entries.append((plan_sort(plan), label, None))
                continue
            for panel in panels:
                label = f"{base_label} — {panel['name']} — {chain['amount_toman']:,} تومان"
                if needle and needle not in label.casefold() and needle not in code.casefold():
                    continue
                callback = (issue_button(code, panel["id"]) if issue_button
                            else f"v52:buy:{code}:{panel['id']}")
                if len(callback.encode()) > 64:
                    if is_admin:
                        entries.append((plan_sort(plan), label + " — حذف: callback طولانی‌تر از ۶۴ بایت", None))
                    continue
                entries.append((plan_sort(plan), label, callback))
                name = " ".join(str(plan["name"]).split())
                policy = "اولین مصرف" if dict(plan).get("start_policy") == "first_usage" else "روزشمار"
                option_labels[callback] = name if 0 < len(name) <= 25 else f"{name[:12] or volume} · {policy}"
    total = len(entries)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    chunk = entries[(page - 1) * page_size: page * page_size]
    lines = [f"{index}. {label}" for index, (_key, label, _callback) in enumerate(chunk, 1)]
    from collections import Counter
    counts = Counter(option_labels[cb] for _key, _label, cb in chunk if cb)
    rows = [[button(option_labels[callback] if counts[option_labels[callback]] == 1
                    else f"{option_labels[callback]} · {index}", callback)]
            for index, (_key, _label, callback) in enumerate(chunk, 1) if callback]
    if total:
        lines.insert(0, f"صفحهٔ {page} از {pages} — {total} گزینه" + (f" — جستجو: {query}" if needle else ""))
    nav = []
    if page > 1:
        nav.append(button("صفحهٔ قبل", f"v52:riss:{owner_tg_id}:{page-1}:{after}" if owner_tg_id is not None else f"v52:service:page:{page-1}"))
    if page < pages:
        nav.append(button("صفحهٔ بعد", f"v52:riss:{owner_tg_id}:{page+1}:{after}" if owner_tg_id is not None else f"v52:service:page:{page+1}"))
    if owner_tg_id is None and (total or needle):
        nav.append(button("🔎 جستجو", "v52:service:search"))
    if nav:
        rows.append(nav)
    return lines, rows


async def quote(ctx, plan_code, *, panel_id=None, owner_tg_id=None, issuance_page=1, issuance_after=0):
    actor_id, bot_id = ctx["actor_tg_id"], ctx["bot_id"]
    with database.get_db() as conn:
        _, chosen_plan, choices, _, _ = _scope(conn, actor_id, bot_id, plan_code, panel_id, persona=ctx.get("persona"), owner_tg_id=owner_tg_id)
    from panel_adapters.models import check_plan_start
    policy = dict(chosen_plan).get("start_policy", "immediate")
    start_error = None
    for panel in choices:
        panel_id = panel["id"]
        if policy != "immediate":
            try:
                await check_plan_start(database._get_panel_adapter(panel_id), chosen_plan)
            except ValueError as exc:
                start_error = exc
                continue
        try:
            protocols, labels = {}, {}
            visible, _, enabled = await _observe(panel_id, count_required=bool(panel["max_clients"]),
                                                 protocols=protocols, labels=labels)
        except (ValueError, RuntimeError):
            continue
        inbound_ids = resolve_inbound_ids(panel) or tuple(sorted(enabled)[:1])
        if not inbound_ids or not set(inbound_ids) <= enabled:
            continue
        with database.get_db() as conn, _atomic(conn):
            bot, plan, (current,), buyer, scope = _scope(conn, actor_id, bot_id, plan_code, panel_id, persona=ctx.get("persona"), owner_tg_id=owner_tg_id)
            if (current["revision"], current["max_clients"]) != (panel["revision"], panel["max_clients"]):
                continue
            inflight = conn.execute(
                "SELECT COUNT(*) FROM capacity_reservations WHERE panel_id=? AND state='active' AND account_id IS NULL",
                (panel_id,),
            ).fetchone()[0]
            if current["max_clients"] and _effective_panel_count(conn, panel_id, visible) + inflight >= current["max_clients"]:
                continue
            now = int(time.time())
            if dict(plan).get("start_policy", "immediate") != policy:
                raise ValueError("سیاست آغاز اعتبار تغییر کرد؛ دوباره انتخاب کنید.")
            from eligibility_service import valid_plan_days
            plan_days = valid_plan_days(plan["days"])
            quota_bytes = int(plan["gb"] * GIB)
            duration = plan_days * 86400 if plan_days is not None else 0
            if not 0 <= quota_bytes <= 2**63 - 1 or not 0 < duration <= 253402300799 - now:
                raise ValueError("حجم یا مدت تعرفه معتبر نیست.")
            chain = price_chain(conn, plan_code=plan_code, seller_key=scope["seller_key"], now=now, **buyer)
            navigation = ({"issuance_page": issuance_page, "issuance_after": issuance_after}
                          if owner_tg_id is not None and owner_tg_id != actor_id else {})
            return create_quote(
                conn, actor_tg_id=actor_id, bot_id=bot_id, merchant_key=bot["merchant_key"],
                purpose="vpn_buy", amount_toman=chain["amount_toman"], price_edges=chain["price_edges"],
                plan_code=plan_code, panel_id=panel_id, now=now,
                spec={**navigation, "plan_code": plan_code, "panel_id": panel_id, "panel_revision": panel["revision"],
                      "panel_name": panel["name"], "plan_name": plan["name"], "seller_key": scope["seller_key"],
                      "buyer_rep_id": scope["buyer_rep_id"], "owner_tg_id": scope["owner_tg_id"],
                      "quota_bytes": quota_bytes, "duration_seconds": duration, "start_policy": policy, "inbound_ids": list(inbound_ids),
                      "inbound_labels": {str(i): labels[str(i)] for i in inbound_ids if str(i) in labels},
                      "inbound_protocols": {str(i): next(iter(protocols[i])) for i in inbound_ids
                                            if len(protocols.get(i, ())) == 1}},
            )
    if start_error:
        raise start_error
    raise CapacityUnavailable("ظرفیت یا ورودی قابل فروش برای این تعرفه تأیید نشد.")


async def create_sale_order(ctx, quote_id, *, payment_rail="card_to_card", finalize=None):
    actor_id, bot_id = ctx["actor_tg_id"], ctx["bot_id"]
    from runtime_workers import require_service_admission

    require_service_admission(ctx, "vpn_buy")
    with database.get_db() as conn:
        frozen = load_quote_for_actor(conn, quote_id, actor_id, bot_id, now=int(time.time()))
        validate_issuance_rail(frozen, payment_rail)
        panel_id, plan_code = frozen["panel_id"], frozen["plan_code"]
        if (frozen["purpose"] != "vpn_buy" or panel_id is None
                or panel_id != frozen["spec"].get("panel_id") or plan_code != frozen["spec"].get("plan_code")):
            raise ValueError("پیش‌نمایش خرید به پنل مقید نشده است. دوباره پیش‌نمایش بگیرید.")
        limits = conn.execute("SELECT max_clients FROM panels WHERE id=?", (panel_id,)).fetchone()
        if limits is None:
            raise CapacityUnavailable("پنل خرید در دسترس نیست.")
        limit = limits["max_clients"]
        allocated = _allocated_count(conn, panel_id) if limit else None
    if frozen["spec"].get("start_policy") == "first_usage":
        from panel_adapters.models import check_plan_start
        await check_plan_start(database._get_panel_adapter(panel_id), frozen["spec"])
    visible, observed_at, enabled = await _observe(panel_id, count_required=bool(limit))
    with database.get_db() as conn, _atomic(conn):
        now = int(time.time())
        bot, _, (panel,), _, scope = _scope(
            conn, actor_id, bot_id, plan_code, panel_id, persona=ctx.get("persona"),
            owner_tg_id=frozen["spec"].get("owner_tg_id"),
        )
        if (bot["merchant_key"] != frozen["merchant_key"]
                or any(scope[key] != frozen["spec"].get(key)
                       for key in ("seller_key", "buyer_rep_id", "owner_tg_id"))):
            raise ValueError("مالکیت یا فروشنده تغییر کرده است. دوباره پیش‌نمایش بگیرید.")
        if (panel["max_clients"] != limit or panel["revision"] != frozen["spec"].get("panel_revision")
                or not set(frozen["spec"]["inbound_ids"]) <= enabled):
            raise CapacityUnavailable("پنل یا ورودی خرید تغییر کرده است. دوباره پیش‌نمایش بگیرید.")
        if limit and _allocated_count(conn, panel_id) != allocated:
            raise CapacityUnavailable("ظرفیت هنگام بررسی تغییر کرد. دوباره تلاش کنید.")
        try:
            order = create_order(
                conn, quote_id=quote_id, actor_tg_id=actor_id, bot_id=bot_id, payment_rail=payment_rail,
                now=now, capacity_snapshot_count=_effective_panel_count(conn, panel_id, visible) if limit else None,
                capacity_snapshot_at=observed_at if limit else None,
            )
            return finalize(conn, order, now) if finalize is not None else order
        except CapacityFull as exc:
            raise CapacityUnavailable("ظرفیت فروش این پنل تکمیل شده است.") from exc


def customer_issuance(quote):
    spec = (quote.get("snapshot") or {}).get("spec") or quote.get("spec") or {}
    owner = spec.get("owner_tg_id")
    return (quote.get("purpose") == "vpn_buy" and type(owner) is int
            and spec.get("buyer_rep_id") is not None and owner != quote.get("actor_tg_id"))


def validate_issuance_rail(quote, rail):
    if rail != "wallet" and customer_issuance(quote):
        raise ValueError("صدور برای مشتری از اعتبار خود نماینده انجام می‌شود.")
