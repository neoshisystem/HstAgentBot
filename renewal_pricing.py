"""One seller/payer/price resolution for renewal menus and frozen checkout quotes."""
from types import SimpleNamespace

from pricing_service import price_chain
from quote_service import _bot_context


def price_for_renewal(conn, *, binding, actor_tg_id, bot_id, role, plan_code,
                      root_personal=False, now=None):
    seller = str(binding.get("seller_key") or (
        f"rep:{int(binding['rep_id'])}" if binding.get("rep_id") is not None else "root"))
    payer = actor_tg_id if root_personal or binding.get("owner_tg_id") is None else int(binding["owner_tg_id"])
    bot = _bot_context(conn, bot_id)
    if str(role).lower() == "rep":
        from bot_context_service import authorize_checkout_route
        route = authorize_checkout_route(conn, SimpleNamespace(bot=SimpleNamespace(id=bot_id)),
                                         actor_tg_id=actor_tg_id, action="rep_renew", account_id=int(binding["id"]))
        seller = str(route["seller_key"])
    elif bot["merchant_key"] != seller:
        raise ValueError("فروشنده حساب با هویت ثبت‌شده بات مطابقت ندارد.")
    result = price_chain(conn, plan_code=plan_code, seller_key=seller, buyer_tg_id=payer,
                         purpose="personal_use" if root_personal else "vpn_renew", now=now)
    return {**result,"payer_tg_id":payer}


def menu(ctx, persona, account_id, *, show_all=False, page=1):
    import database
    from access_service import authorize_account
    from ui_v52 import button, render_page
    actor = int(ctx["actor_tg_id"])
    if not authorize_account({"actor_tg_id":actor,"rep_id":ctx.get("rep_id")},account_id,"renew"):
        raise PermissionError("اختیار تمدید این حساب وجود ندارد.")
    with database.get_db() as conn:
        account = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",(account_id,)).fetchone()
        if account is None:
            raise ValueError("اکانت موردنظر یافت نشد.")
        plans = conn.execute("SELECT * FROM pricing_plans WHERE is_active=1 ORDER BY sort_order,plan_code").fetchall()
        priced = []
        for plan in plans:
            pricing = price_for_renewal(conn,binding=dict(account),actor_tg_id=actor,bot_id=int(ctx["bot_id"]),
                                        role="rep" if persona=="rep" else "user",plan_code=plan["plan_code"])
            priced.append({**dict(plan),"amount_toman":pricing["amount_toman"]})
    per_page = 10
    pages = max(1,(len(priced)+per_page-1)//per_page) if show_all else 1
    page = min(max(1,int(page)),pages)
    quick = [p for p in priced if p.get("is_quick")]
    selected = priced[(page-1)*per_page:page*per_page] if show_all else (quick or priced)[:5]
    rows = [[button(f"{p['name']} · {p['amount_toman']:,} تومان", f"v52:renew:{account_id}:{p['plan_code']}")]
            for p in selected]
    if show_all:
        nav = []
        if page > 1:
            nav.append(button("صفحهٔ قبل",f"v52:renewplans:{account_id}:{page-1}"))
        if page < pages:
            nav.append(button("صفحهٔ بعد",f"v52:renewplans:{account_id}:{page+1}"))
        if nav:
            rows.append(nav)
    else:
        rows.append([button("سایر تعرفه‌ها / کاتالوگ کامل",f"v52:renew:{account_id}:catalog")])
    text = f"حساب: {account_id}\nقیمت فعلی تعرفه‌ها برای پرداخت‌کنندهٔ همین حساب نمایش داده شده است."
    if show_all:
        text += f"\nصفحهٔ {page} از {pages}"
    if not priced:
        text += "\nتعرفهٔ فعالی وجود ندارد."
    return render_page("تمدید سرویس",text,persona=persona,rows=rows,
                       parent_callback=f"v52:sub:{account_id}" if persona=="rep" else f"v52:home:{persona}")
