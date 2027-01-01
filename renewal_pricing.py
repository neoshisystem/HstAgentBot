"""One seller/payer/price resolution for renewal menus and frozen checkout quotes."""
from pricing_service import PricingError, price_chain


def price_for_renewal(conn, *, binding, actor_tg_id, bot_id, role, plan_code,
                      root_personal=False, now=None):
    from checkout_identity import account_checkout_identity, bind_customer_price, representative_funding

    account = conn.execute("SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL",
                           (int(binding["id"]),)).fetchone()
    if account is None:
        raise ValueError("حساب برای تمدید در دسترس نیست.")
    scope = account_checkout_identity(conn, actor_id=actor_tg_id, bot_id=bot_id,
                                      account=account, as_rep=representative_funding(conn, account, actor_tg_id))
    # A manager can sponsor a customer's renewal using their own funds.
    # The customer's tier still determines their service price.
    priced_customer = scope["owner"] or actor_tg_id
    buyer = ({"buyer_rep_id": scope["buyer_rep"]} if scope["buyer_rep"] is not None
             else {"buyer_tg_id": priced_customer})
    result = price_chain(conn, plan_code=plan_code, seller_key=scope["funding_seller"], **buyer,
                         purpose="personal_use" if root_personal else "vpn_renew", now=now)
    result = bind_customer_price(result, scope)
    return {**result, "payer_tg_id": actor_tg_id, "account_checkout": scope,
            "price_subject_tg_id": priced_customer if scope["buyer_rep"] is None else None}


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
        import config
        exempt = (persona == "admin" and ctx.get("is_root") and actor == int(config.ADMIN_TELEGRAM_ID)
                  and account["is_personal_use"] and account["owner_tg_id"] == actor
                  and account["seller_key"] == "root" and conn.execute(
                      "SELECT 1 FROM bot_registry WHERE bot_id=? AND is_primary=1 AND status='active' AND rep_id IS NULL",
                      (ctx["bot_id"],)).fetchone() is not None)
        priced = []
        for plan in plans:
            try:
                pricing = price_for_renewal(conn,binding=dict(account),actor_tg_id=actor,bot_id=int(ctx["bot_id"]),
                                            role="rep" if persona=="rep" else "user",plan_code=plan["plan_code"],
                                            root_personal=bool(exempt))
            except PricingError:
                continue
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
    text = "قیمت تعرفه‌ها برای پرداخت‌کنندهٔ مجاز همین درخواست نمایش داده شده است."
    if show_all:
        text += f"\nصفحهٔ {page} از {pages}"
    if not priced:
        text += "\nتعرفهٔ فعالی وجود ندارد."
    return render_page("تمدید سرویس",text,persona=persona,rows=rows,
                       parent_callback=f"v52:account:{account_id}")
