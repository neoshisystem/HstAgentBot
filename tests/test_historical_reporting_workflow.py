"""Financial reports, historical ownership and reachable root/renewal readers."""
import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import database
import goods_service
import goods_delivery
import goods_ui
import paid_goods
import rep_bot
import report_service
from financial_service import post_entry
from quote_service import create_quote
from test_callback_confirmations import BOT, OTHER_BOT, DISABLED_BOT, OWNER, ROOT, _button, _press, _select, db
from test_paid_goods_worker import product, _bot
from test_paid_renewal_worker import panel, _approve_card
from test_v52_ledger_views import _add_rep, _ledger


def _history(conn, oid, *, amount=1000, status="completed", product_id=None, payer=OWNER,
             purpose="vpn_renew", created=100):
    spec = {"payer_tg_id":payer,"is_test":False}
    if purpose in {"vpn_renew","vpn_addon"}:
        spec.update(account_revision=1,acl_revision=1,panel_revision=1)
    quote = create_quote(conn,actor_tg_id=OWNER,bot_id=BOT,merchant_key="root",purpose=purpose,
                         amount_toman=amount,spec=spec,price_edges=[],
                         account_id=303 if purpose=="vpn_renew" else None,product_id=product_id,panel_id=9,now=created)
    conn.execute("INSERT INTO payment_orders(order_id,quote_id,actor_tg_id,bot_id,merchant_key,purpose,"
                 "payment_rail,amount_toman,status,received_toman,created_at,expires_at) "
                 "VALUES(?,?,?,?,'root',?,'card_to_card',?,?,?,?,?)",
                 (oid,quote["quote_id"],OWNER,BOT,purpose,amount,status,amount if status in {"accepted","completed"} else 0,created,created+1800))
    return quote


def _operation(conn, oid, *, bot=BOT, state="needs_reconciliation", updated=100):
    conn.execute("INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,"
                 "request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,created_at,updated_at) "
                 "VALUES(?,?,?,303,9,'vpn_renew','PRIVATE-REQUEST','{}',?,?,?,?,100,?)",
                 (oid,OWNER,bot,state,"lock:"+oid,"PRIVATE-TOKEN","intent:"+oid,updated))


def _edge(conn):
    conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,active,started_at) "
                 "VALUES(601,'root',202,'credit',1,1)")


def test_wholesale_excludes_cashback_settlement_and_uses_historical_owner(panel):
    with database.get_db() as conn:
        _edge(conn)
        _add_rep(conn,205,"OTHER-PARENT")
        _history(conn,"sale")
        for key,tx,amount in [("order:sale:capture:edge:601","debit",100),
                              ("order:sale:cashback:source:edge:601","debit",50),
                              ("order:sale:settle:edge:601","credit",70),
                              ("order:sale:unrelated","debit",90)]:
            post_entry(conn,rep_id=202,user_id=None,transaction_type=tx,amount=amount,balance_after=0,
                       description="offline report fixture",actor_id=ROOT,business_key=key,
                       merchant_key="root",ledger_scope="edge",edge_id=601,order_id="sale")
        conn.execute("UPDATE rep_edges SET parent_key='rep:205' WHERE id=601")
        metrics = report_service.nightly_metrics(1,1000,conn=conn)
        assert metrics["gross_sales_toman"] == 1000
        assert metrics["wholesale_cost_toman"] == 100
        assert metrics["wholesale_costs_by_edge"][0]["posting_count"] == 1
        assert metrics["top_3_representatives"] == [{"representative_key":"root","edge_postings":1,"edge_cost_toman":100}]


def test_report_pins_one_snapshot_during_concurrent_completion(panel, monkeypatch):
    with database.get_db() as conn:
        _history(conn,"first",amount=1000)
    original = report_service._mapping_rows
    changed = []
    def interleave(conn,sql,params=()):
        rows = original(conn,sql,params)
        if "SELECT merchant_key,COUNT(*) AS order_count" in sql and not changed:
            changed.append(True)
            with database.get_db() as writer:
                _history(writer,"second",amount=500)
        return rows
    monkeypatch.setattr(report_service,"_mapping_rows",interleave)
    with database.get_db() as conn:
        assert not conn.in_transaction
        first = report_service.nightly_metrics(1,1000,conn=conn)
        assert sum(r["gross_toman"] for r in first["panel_metrics"]) == first["gross_sales_toman"] == 1000
        assert not conn.in_transaction
        second = report_service.nightly_metrics(1,1000,conn=conn)
        assert sum(r["gross_toman"] for r in second["panel_metrics"]) == second["gross_sales_toman"] == 1500


def test_report_preserves_caller_transaction_and_rolls_back_owned_read_on_error(panel,monkeypatch):
    with database.get_db() as conn:
        _history(conn,"first")
        assert conn.in_transaction
        report_service.nightly_metrics(1,1000,conn=conn)
        assert conn.in_transaction
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0] == 0
        def fail(*args,**kwargs):
            raise RuntimeError("offline report fault")
        monkeypatch.setattr(report_service,"_mapping_rows",fail)
        with pytest.raises(RuntimeError):
            report_service.nightly_metrics(1,1000,conn=conn)
        assert not conn.in_transaction


@pytest.mark.parametrize("scope", ["rep","edge","merchant"])
def test_new_parent_cannot_read_previous_parent_ledger(panel,scope):
    with database.get_db() as conn:
        _add_rep(conn,204,"CHILD")
        _add_rep(conn,205,"NEW-PARENT")
        conn.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,active,started_at) "
                     "VALUES(602,'rep:202',204,'credit',1,1)")
        _ledger(conn,rep_id=204,merchant="rep:202",scope="edge",edge_id=602,amount=900,
                code="OLD-PARENT-PRIVATE",email="private@old.invalid")
        conn.execute("UPDATE rep_edges SET parent_key='rep:205' WHERE id=602")
        _ledger(conn,rep_id=204,merchant="rep:205",scope="edge",edge_id=602,amount=100,
                code="NEW-PARENT-OWN",email="new@safe.invalid")
    def read(rep,page=1):
        args = {"scope":scope,"page":page,"page_size":1}
        if scope=="rep":
            args["rep_id"]=rep
        else:
            args["merchant_key"]=f"rep:{rep}"
        if scope=="edge":
            args["edge_id"]=602
        return database.get_financial_ledger_paginated(**args)
    for owner,code in [(202,"OLD-PARENT-PRIVATE"),(205,"NEW-PARENT-OWN")]:
        rows,total,pages = read(owner,99)
        assert total==pages==1
        assert rows[0]["account_code"] == code
    assert len(database.get_financial_ledger_paginated(scope="root")[0]) == 2


def test_nonempty_legacy_goods_report_renders_and_excludes_reservations(product):
    with database.get_db() as conn:
        conn.execute("UPDATE digital_inventory SET status='sold',sold_to_tg_id=?,sold_at=100 WHERE product_id=?",(OWNER,product["id"]))
        conn.execute("INSERT INTO digital_inventory(product_id,secret_cipher,status,sold_to_tg_id,created_at) "
                     "VALUES(?,'PRIVATE-RESERVED','reserved',102,100)",(product["id"],))
    page = _press(f"v52:shop:sales:{product['id']}:1",actor=ROOT,role="super_admin")
    assert "تعداد کل فروش: 1" in page.text,page.text
    assert str(OWNER) in page.text and "PRIVATE" not in page.text


def test_goods_report_waits_for_actual_completion_and_has_all_delivery_types(product):
    preview = _press(f"v52:goods:{product['id']}")
    _,now = _approve_card(_press(_button(preview,"v52:order:")))
    paid_goods.process_pending(clock=lambda:now)
    assert goods_service.product_sales(product["id"])["total"] == 0
    async def send(**kwargs):
        return SimpleNamespace(message_id=82)
    asyncio.run(goods_delivery.deliver_pending(_bot(send),clock=lambda:now))
    report = goods_service.product_sales(product["id"])
    assert report["total"] == 1 and report["sales"][0]["amount_toman"] == 23000
    with database.get_db() as conn:
        conn.execute("UPDATE payment_orders SET status='closed_refunded'")
    assert goods_service.product_sales(product["id"])["total"] == 0


@pytest.mark.parametrize("delivery", ["manual_fulfill","file_document"])
def test_goods_report_includes_completed_order_without_inventory(product,delivery):
    with database.get_db() as conn:
        conn.execute("UPDATE digital_products SET delivery_type=? WHERE id=?",(delivery,product["id"]))
        _history(conn,"digital-real",purpose="digital_product_buy",product_id=product["id"],payer=102)
        _history(conn,"digital-pending",purpose="digital_product_buy",product_id=product["id"],status="accepted")
    report = goods_service.product_sales(product["id"])
    assert report["total"] == 1
    assert report["sales"][0]["sold_to_tg_id"] == 102
    page = _press(f"v52:shop:sales:{product['id']}:1",actor=ROOT,role="super_admin")
    assert "تعداد کل فروش: 1" in page.text,page.text


def test_goods_sales_pagination_counts_orders_once_and_clamps_page(product):
    with database.get_db() as conn:
        for i in range(12):
            _history(conn,f"sale-{i:02}",purpose="digital_product_buy",product_id=product["id"],created=100+i)
    a = goods_service.product_sales(product["id"])
    b = goods_service.product_sales(product["id"],page=99)
    assert (a["total"],a["total_pages"],len(a["sales"])) == (12,2,10)
    assert (b["page"],len(b["sales"])) == (2,2)
    assert not {r["order_id"] for r in a["sales"]}&{r["order_id"] for r in b["sales"]}
    page = _press(f"v52:shop:sales:{product['id']}:1",actor=ROOT,role="super_admin")
    next_page = _press(_button(page,f"v52:shop:sales:{product['id']}:2"),actor=ROOT,role="super_admin")
    assert "صفحهٔ 2 از 2" in next_page.text


@pytest.mark.parametrize("fixed,discount,price,expected",[(77777,1500,100001,77777),(None,1234,999,876),(None,5000,101,51)])
def test_renewal_menu_matches_actual_frozen_quote(panel,fixed,discount,price,expected):
    from policy_registry import seed_tier_defaults
    with database.get_db() as conn:
        database.ensure_plan_catalog_schema(conn)
        database.ensure_tier_plan_prices_table(conn)
        seed_tier_defaults(conn)
        conn.execute("UPDATE tier_policies SET discount_bps=? WHERE actor_type='end_user' AND tier_code='normal'",(discount,))
        conn.execute("UPDATE pricing_plans SET user_price=?,is_quick=1 WHERE plan_code='20gb_30d'",(price,))
        if fixed is not None:
            conn.execute("INSERT INTO tier_plan_prices(tier_key,role_scope,plan_code,custom_price_toman,updated_at) "
                         "VALUES('normal','end_user','20gb_30d',?,100)",(fixed,))
    menu = _press("v52:renew:303")
    callback = _button(menu,"v52:renew:303:20gb_30d")
    label = next(b.text for r in menu.markup.inline_keyboard for b in r if b.callback_data==callback)
    assert f"{expected:,} تومان" in label,label
    preview = _press(callback)
    assert f"{expected:,} تومان" in preview.text,preview.text
    assert _select("SELECT amount_toman FROM quotes ORDER BY rowid DESC LIMIT 1")[0] == expected


def test_renewal_catalog_is_reachable_and_private_scope_is_enforced(panel):
    menu = _press("v52:renew:303")
    catalog = _press(_button(menu,"v52:renew:303:catalog"))
    assert "تمدید سرویس" in catalog.text,catalog.text
    assert any(b.callback_data=="v52:renew:303:20gb_30d" for r in catalog.markup.inline_keyboard for b in r)
    assert "مجاز نیست" in _press("v52:renew:303",actor=102).text


def test_root_queue_finds_old_pending_operation_across_bots(panel):
    with database.get_db() as conn:
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?",(OTHER_BOT,))
        _operation(conn,"old-pending",bot=OTHER_BOT,updated=1)
        for i in range(25):
            _operation(conn,f"done-{i:02}",state="succeeded",updated=200+i)
    page = _press("v52:ops",actor=ROOT,role="super_admin")
    assert "old-pending" in page.text,page.text
    assert str(OTHER_BOT) in page.text
    assert "done-" not in page.text
    detail = _press(_button(page,"v52:reconcile:old-pending"),actor=ROOT,role="super_admin")
    assert "old-pending" in detail.text and "PRIVATE" not in detail.text


def test_root_queue_paginates_pending_and_retains_disabled_bot_obligations(panel):
    with database.get_db() as conn:
        for i in range(23):
            _operation(conn,f"pending-{i:02}",bot=DISABLED_BOT if i==0 else BOT,updated=100+i)
    page = _press("v52:ops",actor=ROOT,role="super_admin")
    assert "صفحهٔ 1 از 2" in page.text
    second = _press(_button(page,"v52:ops:2"),actor=ROOT,role="super_admin")
    assert "pending-00" in second.text and str(DISABLED_BOT) in second.text
    for p in (page,second):
        assert "PRIVATE" not in p.text
        assert len(p.text.encode("utf-16-le"))//2 <= 4096
        assert all(len(b.callback_data.encode())<=64 for row in p.markup.inline_keyboard for b in row if b.callback_data)


def test_operation_loader_rejects_forged_root_and_unregistered_bot(panel):
    ctx = {"actor_tg_id":OWNER,"bot_id":BOT,"is_root":True}
    with pytest.raises(PermissionError):
        rep_bot._load_panel_operations(ctx)
    ctx.update(actor_tg_id=ROOT,bot_id=99999)
    with pytest.raises(PermissionError):
        rep_bot._load_panel_operations(ctx)


def test_renewal_customer_price_in_representative_bot_uses_actual_seller_cost(panel):
    from policy_registry import seed_tier_defaults
    with database.get_db() as conn:
        seed_tier_defaults(conn)
        _edge(conn)
        conn.execute("UPDATE representatives SET tier='normal',markup_bps=1000 WHERE id=202")
        conn.execute("UPDATE tier_policies SET discount_bps=500 WHERE actor_type='end_user' AND tier_code='normal'")
        conn.execute("UPDATE bot_registry SET rep_id=202 WHERE bot_id=?",(OTHER_BOT,))
        conn.execute("UPDATE accounts SET seller_key='rep:202',rep_id=202 WHERE id=303")
        conn.execute("UPDATE pricing_plans SET rep_price=10000,user_price=50000,is_quick=1 WHERE plan_code='20gb_30d'")
    menu = _press("v52:renew:303",bot=OTHER_BOT)
    callback = _button(menu,"v52:renew:303:20gb_30d")
    label = next(b.text for r in menu.markup.inline_keyboard for b in r if b.callback_data==callback)
    assert "10,450 تومان" in label,label
    preview = _press(callback,bot=OTHER_BOT)
    assert "10,450 تومان" in preview.text,preview.text


def test_root_renewal_menu_uses_customer_tier_not_admin_tier(panel):
    from policy_registry import seed_tier_defaults
    with database.get_db() as conn:
        database.ensure_tier_plan_prices_table(conn)
        seed_tier_defaults(conn)
        conn.execute("UPDATE pricing_plans SET is_quick=1 WHERE plan_code='20gb_30d'")
        conn.execute("UPDATE bot_users SET tier='gold' WHERE telegram_id=?",(ROOT,))
        conn.execute("UPDATE tier_policies SET discount_bps=9000 WHERE actor_type='end_user' AND tier_code='gold'")
        conn.execute("INSERT INTO tier_plan_prices(tier_key,role_scope,plan_code,custom_price_toman,updated_at) "
                     "VALUES('normal','end_user','20gb_30d',77777,100)")
    menu = _press("v52:renew:303",actor=ROOT,role="super_admin")
    callback = _button(menu,"v52:renew:303:20gb_30d")
    assert "77,777" in next(b.text for r in menu.markup.inline_keyboard for b in r if b.callback_data==callback)
    preview = _press(callback,actor=ROOT,role="super_admin")
    assert "77,777 تومان" in preview.text,preview.text
    quote = _select("SELECT spec_json,price_edges_json FROM quotes ORDER BY rowid DESC LIMIT 1")
    spec = json.loads(quote["spec_json"])["spec"]
    assert spec["price_subject_tg_id"] == OWNER
    assert spec["account_checkout"]["owner"] == OWNER
    assert spec["payer_tg_id"] == ROOT
    assert json.loads(quote["price_edges_json"])[-1]["source_key"] == f"wallet:root:{ROOT}"


def test_managed_report_connection_is_in_one_read_transaction(panel,monkeypatch):
    original = report_service._mapping_rows
    transactions = []
    def read(conn,sql,params=()):
        transactions.append(conn.in_transaction)
        return original(conn,sql,params)
    monkeypatch.setattr(report_service,"_mapping_rows",read)
    report_service.nightly_metrics(1,1000)
    assert transactions and all(transactions)


def test_renewal_full_catalog_paginates_without_interpreting_catalog_as_plan(panel):
    with database.get_db() as conn:
        for i in range(13):
            conn.execute("INSERT INTO pricing_plans(plan_code,name,gb,days,rep_price,user_price,is_active) "
                         "VALUES(?,?,1,1,100,200,1)",(f"extra-{i:02}",f"Plan {i}"))
    first = _press("v52:renew:303:catalog")
    second = _press(_button(first,"v52:renewplans:303:2"))
    assert "صفحهٔ 2 از" in second.text
    assert any(b.callback_data.startswith("v52:renew:303:") for r in second.markup.inline_keyboard for b in r if b.callback_data)


def test_disabled_current_bot_is_refused_but_other_registered_obligations_remain_visible(panel):
    ctx = {"actor_tg_id":ROOT,"bot_id":DISABLED_BOT}
    with pytest.raises(PermissionError):
        rep_bot._load_panel_operations(ctx)
    with database.get_db() as conn:
        _operation(conn,"not-registered",bot=99999)
        _operation(conn,"registered",bot=BOT)
    rows = rep_bot._load_panel_operations({"actor_tg_id":ROOT,"bot_id":BOT})
    assert [r["operation_id"] for r in rows] == ["registered"]


def test_legacy_goods_report_escapes_markup_and_handles_unknown_date(product):
    with database.get_db() as conn:
        conn.execute("UPDATE digital_products SET title='<b>literal & title</b>' WHERE id=?",(product["id"],))
        conn.execute("UPDATE digital_inventory SET status='sold',sold_to_tg_id=?,sold_at='bad-date' WHERE product_id=?",(OWNER,product["id"]))
    text,rows = goods_ui.show_sales_report({"actor_tg_id":ROOT},product["id"])
    assert "&lt;b&gt;literal &amp; title&lt;/b&gt;" in text and "نامشخص" in text


def test_root_queue_shows_sanitized_node_proof_and_returns(panel):
    from operation_reports import operation_page
    with database.get_db() as conn:
        for name, evidence in (
            ("node-pending", '{"node_apply_unverified":true,"secret":"PRIVATE_NODE_MARKER"}'),
            ("not-verified-string", '{"node_apply_unverified":"true"}'),
            ("legacy", '{"reason":"legacy"}'),
            ("malformed", 'not-json'),
        ):
            _operation(conn, name)
            conn.execute("UPDATE panel_operations SET evidence_json=? WHERE operation_id=?", (evidence, name))
        _operation(conn, "historical-terminal", state="definite_failure")
        conn.execute("UPDATE panel_operations SET evidence_json=? WHERE operation_id='historical-terminal'",
                     ('{"node_apply_unverified":true}',))
        before = [tuple(r) for r in conn.execute("SELECT * FROM panel_operations ORDER BY operation_id")]
    ctx = {"actor_tg_id":ROOT,"bot_id":BOT}
    result = operation_page(ctx)["operations"]
    assert {r["operation_id"]: r["node_apply_unverified"] for r in result} == {
        "node-pending": True, "not-verified-string": False, "legacy": False, "malformed": False,
    }
    assert all("evidence_json" not in r and "PRIVATE" not in str(r) for r in result)
    page = _press("v52:ops", actor=ROOT, role="super_admin")
    assert "تأیید نودها ناقص" in page.text and "PRIVATE_NODE_MARKER" not in page.text
    detail = _press("v52:reconcile:node-pending", actor=ROOT, role="super_admin")
    assert "تأیید نودها ناقص" in detail.text and "مستر" in detail.text
    assert "PRIVATE_NODE_MARKER" not in detail.text
    assert "v52:ops" in {b.callback_data for row in detail.markup.inline_keyboard for b in row}
    assert not any(b.callback_data == "v52:reconcile:node-pending" for row in detail.markup.inline_keyboard for b in row)
    legacy = _press("v52:reconcile:legacy", actor=ROOT, role="super_admin")
    assert "تأیید نودها ناقص" not in legacy.text
    terminal = _press("v52:reconcile:historical-terminal", actor=ROOT, role="super_admin")
    assert "historical-terminal" in terminal.text
    assert "تأیید نودها ناقص" not in terminal.text
    with database.get_db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM panel_operations ORDER BY operation_id")] == before


def test_root_queue_detail_preserves_page_two_and_clamps_after_shrink(panel):
    with database.get_db() as conn:
        for i in range(23):
            _operation(conn, f"pending-{i:02}", updated=100+i)
    second = _press("v52:ops:2", actor=ROOT, role="super_admin")
    operation = next(b.callback_data for row in second.markup.inline_keyboard for b in row
                     if b.text.startswith("جزئیات pending-00"))
    detail = _press(operation, actor=ROOT, role="super_admin")
    assert "pending-00" in detail.text
    back = _button(detail, "v52:ops:")
    assert back == "v52:ops:2"
    assert "صفحهٔ 2 از 2" in _press(back, actor=ROOT, role="super_admin").text
    with database.get_db() as conn:
        conn.execute("UPDATE panel_operations SET state='succeeded' WHERE operation_id != 'pending-00'")
    shrunk = _press(back, actor=ROOT, role="super_admin")
    assert "pending-00" in shrunk.text and "صفحهٔ 2 از 2" not in shrunk.text
    direct = _press("v52:reconcile:pending-00", actor=ROOT, role="super_admin")
    assert "v52:ops" in {b.callback_data for row in direct.markup.inline_keyboard for b in row}


def test_root_queue_origin_callback_bounded_and_legacy_id_unambiguous(monkeypatch):
    from operations_ui import show_operations
    from v52_router import route_callback
    from config import ADMIN_TELEGRAM_ID
    # Longest permitted origin and ID, including colon-bearing historical IDs.
    oid = "p:2:" + "x" * 32
    assert len(oid) == 36
    root = {"actor_tg_id": ADMIN_TELEGRAM_ID, "bot_id": BOT}
    monkeypatch.setattr(rep_bot.config, "ADMIN_TELEGRAM_ID", ROOT)
    root["actor_tg_id"] = ROOT
    page = show_operations(root, [{"operation_id": oid, "state": "prepared"}],
                           page=999999999, total_pages=999999999)
    cb = next(b.callback_data for row in page.reply_markup.inline_keyboard for b in row
              if b.text.startswith("جزئیات"))
    assert len(cb.encode()) <= 64
    route = route_callback(cb)
    assert route.handler == "show_operations" and route.scope == "root"
    assert route.params == {"operation_id": oid, "queue_page": 999999999}
    legacy = route_callback(f"v52:reconcile:{oid}")
    assert legacy.params == {"operation_id": oid}
    assert route_callback(f"v52:ops:0:{oid}").kind == "error"
    assert route_callback(f"v52:ops:1000000000:{oid}").kind == "error"


def test_root_queue_malformed_historical_id_does_not_hide_valid_rows(panel):
    with database.get_db() as conn:
        _operation(conn, "valid-op", updated=100)
        _operation(conn, "x" * 64, updated=101)
        _operation(conn, "invalid id", updated=102)
        _operation(conn, "y" * 65, updated=103)
    page = _press("v52:ops", actor=ROOT, role="super_admin")
    assert "valid-op" in page.text
    assert "شناسهٔ عملیات خارج از قالب پشتیبانی‌شده" in page.text
    callbacks = [b.callback_data for row in page.markup.inline_keyboard for b in row]
    assert "v52:reconcile:valid-op" in callbacks
    assert all(len(cb.encode()) <= 64 for cb in callbacks)
    assert not any("invalid id" in cb or "x" * 40 in cb or "y" * 40 in cb for cb in callbacks)
    assert "عملیات معلقی برای تطبیق وجود ندارد" not in page.text
