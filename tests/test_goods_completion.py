"""Purchase and fulfillment regression for the fifteen goods criteria."""
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
import database
import goods_fulfillment as fulfillment
import goods_service as goods
from test_callback_confirmations import BOT, OWNER, ROOT, _select, _press, _button, _type_as_root, db
from test_paid_renewal_worker import panel
from test_paid_goods_worker import product, _product, _buy, _stage, _preview


def test_r168_persian_replay(product):
    now=_buy(_product("manual_fulfill"));_stage(now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    claim=fulfillment.claim_manual_order(order,ROOT,now=now)
    fulfillment.complete_manual_order(order,ROOT,"اطلاعات فارسی",claim_token=claim["claim_token"],now=now)
    assert fulfillment.complete_manual_order(order,ROOT,"اطلاعات فارسی",claim_token=claim["claim_token"],now=now)["replayed"]


def test_r154_no_duplicate_secret_across_products(product):
    a=goods.import_inventory(product["id"],["راز یکسان","راز یکسان"])
    assert len(a)==1
    assert len(goods.import_inventory(product["id"],["راز یکسان"]))==0
    other=goods.save_product(product_code="other",title="Other",category_id=7,delivery_type="auto_inventory",user_price=23000)
    assert len(goods.import_inventory(other["id"],["راز یکسان"]))==0


def test_r152_replay_after_sale_does_not_take_spare(product):
    now=_buy(product);_stage(now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    spare=goods.import_inventory(product["id"],["spare"])[0]
    before=_select("SELECT id FROM digital_inventory WHERE order_id=?",(order,))[0]
    assert goods.reserve_inventory(product["id"],order,now=now)["inventory_id"]==before
    assert _select("SELECT status FROM digital_inventory WHERE id=?",(spare,))[0]=="available"


def test_r146_buyer_cannot_claim(product):
    now=_buy(_product("manual_fulfill"));_stage(now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    with pytest.raises(PermissionError):
        fulfillment.claim_manual_order(order,OWNER,now=now)


import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import rep_bot
import v52_router
from test_callback_confirmations import OTHER_BOT
from test_paid_goods_worker import _deliver, _state, ITEM


CTX={"actor_tg_id":ROOT,"bot_id":BOT,"chat_id":ROOT,"chat_type":"private","is_root":True,"persona":"admin"}


def manual_ready(product):
    now=_buy(_product("manual_fulfill"));_stage(now)
    return _select("SELECT order_id FROM payment_orders")[0],now


def test_r009_r145_draft_bound_and_error_retains_retry(product):
    order,now=manual_ready(product)
    _press("v52:fulfill:"+order,actor=ROOT,role="super_admin")
    _type_as_root("محتوای آزمون")
    # Same live draft must survive a callback for a different (nonexistent) order.
    before=v52_router.DEFAULT_FSM.peek(CTX,now=int(time.time())).payload.copy()
    _press("v52:fulfill:old-order",actor=ROOT,role="super_admin")
    assert v52_router.DEFAULT_FSM.peek(CTX,now=int(time.time())).payload==before
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_manual_audit BEFORE INSERT ON audit_logs "
                     "WHEN NEW.action='goods_manual_completed' BEGIN SELECT RAISE(ABORT,'fixture audit'); END")
    _press("v52:fulfill:"+order,actor=ROOT,role="super_admin")
    assert v52_router.DEFAULT_FSM.peek(CTX,now=int(time.time())).payload==before
    assert _select("SELECT payload_cipher FROM goods_fulfillments")[0] is None
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_manual_audit")
    assert "ثبت تحویل دستی" in _press("v52:fulfill:"+order,actor=ROOT,role="super_admin").text
    assert v52_router.DEFAULT_FSM.peek(CTX,now=int(time.time())) is None


@pytest.mark.parametrize("change",["buyer","blocked","inactive","foreign_seller","foreign_bot"])
def test_r146_current_service_authorization(product,change):
    order,now=manual_ready(product)
    operator=ROOT
    bot=BOT
    with database.get_db() as conn:
        if change=="buyer":operator=OWNER
        if change=="blocked":conn.execute("UPDATE bot_users SET is_blocked=1 WHERE telegram_id=?",(ROOT,))
        if change in ("inactive","foreign_seller"):
            conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) VALUES(991,'r991','Rep',991,'all',?)",(0 if change=="inactive" else 1,))
            conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(991,'rep',991)")
            operator=991
        if change=="foreign_bot":bot=OTHER_BOT
    with pytest.raises(PermissionError):
        fulfillment.claim_manual_order(order,operator,bot_id=bot,now=now)
    assert _select("SELECT state FROM goods_fulfillments")[0]=="awaiting_manual"


def test_r147_status_explicit_resend_replay_race_and_same_payload(product):
    now=_buy(product);_stage(now)
    seen=[]
    async def send(**kw):
        seen.append(kw)
        return SimpleNamespace(message_id=75)
    _deliver(send,now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    # Service works for all goods; card for manual uses same status reader.
    status=fulfillment.delivery_status(CTX,order)
    assert status["fulfillment_state"]=="delivered" and status["outbox_state"]=="sent"
    draft=fulfillment.resend_delivery(CTX,order,now=now)
    def confirm(_):
        try:return fulfillment.resend_delivery(CTX,nonce=draft["nonce"],now=now)["state"]
        except ValueError:return "rejected"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm,range(2)))==["pending","rejected"]
    assert _select("SELECT COUNT(*) FROM delivery_outbox")[0]==1
    _deliver(send,now+1)
    assert len(seen)==2 and seen[0]==seen[1]
    assert _state()==("completed","delivered","sent","complete")


def test_r150_file_snapshot_survives_product_mutation(product):
    p=_product("file_document",file_telegram_id="old-file",file_bot_id=BOT)
    now=_buy(p)
    with database.get_db() as conn:
        conn.execute("UPDATE digital_products SET file_telegram_id='new-file',delivery_type='manual_fulfill' WHERE id=?",(p["id"],))
    _stage(now)
    seen=[]
    async def send(**kw):
        seen.append(kw);return SimpleNamespace(message_id=76)
    _deliver(send,now)
    assert seen==[{"chat_id":OWNER,"document":"old-file"}]
    assert "old-file" not in _select("SELECT reference_cipher FROM goods_quote_files")[0]


def test_r156_defective_prevents_direct_and_queued_sender_and_rolls_back(product):
    now=_buy(product);_stage(now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    item=_select("SELECT id FROM digital_inventory WHERE order_id=?",(order,))[0]
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_return_audit BEFORE INSERT ON audit_logs "
                     "WHEN NEW.action='goods_return_defective' BEGIN SELECT RAISE(ABORT,'fixture'); END")
    with pytest.raises(Exception):
        goods.mark_returned(item,reason="fixture",actor_id=ROOT)
    assert _select("SELECT status FROM digital_inventory")[0]=="sold"
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_return_audit")
    goods.mark_returned(item,reason="fixture",actor_id=ROOT)
    seen=[]
    with pytest.raises(ValueError):
        fulfillment.fulfill_inventory(order,sender=lambda p:seen.append(p),now=now)
    async def send(**kw):seen.append(kw)
    _deliver(send,now)
    assert not seen
    assert _select("SELECT state FROM delivery_outbox")[0]=="delivery_blocked"


def test_r154_parallel_import_reports_counts(product):
    def run(_):
        result=goods.import_inventory(product["id"],["همان راز"])
        return len(result),result.duplicate_count
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run,range(2)))==[(0,1),(1,0)]


def test_r155_count_reclaims_unpaid_only(product,monkeypatch):
    from test_paid_goods_worker import _order_page
    _order_page(product)
    expiry=_select("SELECT expires_at FROM payment_orders")[0]
    monkeypatch.setattr(goods.time,"time",lambda:expiry)
    assert rep_bot._load_digital_stock_counts()[product["id"]]==1
    assert goods.low_stock_events()[0]["available_count"]==1
    assert "موجودی: 1" in _preview(product).text


@pytest.fixture(autouse=True)
def clear_goods_drafts():
    v52_router.DEFAULT_FSM._entries.clear()
    yield
    v52_router.DEFAULT_FSM._entries.clear()


def test_r148_document_wizard_to_purchase_and_delivery(product):
    _press("v52:shop:new",actor=ROOT,role="super_admin")
    _type_as_root("فایل آزمایشی")
    _press("v52:shop:wiz:category:7",actor=ROOT,role="super_admin")
    choice=_press("v52:shop:wiz:delivery:file_document",actor=ROOT,role="super_admin")
    assert "Document" in choice.text
    pages=[]
    async def reply(text,**kw):pages.append(text)
    update=SimpleNamespace(effective_user=SimpleNamespace(id=ROOT),effective_chat=SimpleNamespace(id=ROOT,type="private"),
              message=SimpleNamespace(document=SimpleNamespace(file_id="wizard-file"),reply_text=reply))
    ctx=SimpleNamespace(bot=SimpleNamespace(id=BOT),user_data={},bot_data={})
    assert asyncio.run(rep_bot.handle_goods_document(update,ctx))
    _type_as_root("23000")
    _type_as_root("راهنمای آزمون")
    _press("v52:shop:wiz:audience:all",actor=ROOT,role="super_admin")
    _press("v52:shop:wiz:confirm",actor=ROOT,role="super_admin")
    with database.get_db() as conn:
        p=dict(conn.execute("SELECT * FROM digital_products WHERE title='فایل آزمایشی'").fetchone())
    now=_buy(p);_stage(now)
    seen=[]
    async def send(**kw):seen.append(kw);return SimpleNamespace(message_id=90)
    _deliver(send,now)
    assert seen==[{"chat_id":OWNER,"document":"wizard-file","caption":"راهنمای آزمون","parse_mode":None}]


@pytest.mark.parametrize("change",["disabled","deleted","price","file","bot"])
def test_r149_changes_after_quote_rejected(product,change):
    from test_paid_goods_worker import _preview
    p=_product("file_document",file_telegram_id="fixture",file_bot_id=BOT) if change in {"file","bot"} else product
    if change=="deleted":
        import goods_ui
        callback=_button(_preview(p),"v52:order:")
        goods_ui.confirm_product_delete(CTX,p["id"])
        assert "انتخاب روش پرداخت" not in _press(callback).text
        assert _select("SELECT COUNT(*) FROM payment_orders")[0]==0
        return
    callback=_button(_preview(p),"v52:order:")
    with database.get_db() as conn:
        if change=="disabled":conn.execute("UPDATE digital_products SET is_active=0 WHERE id=?",(p["id"],))
        if change=="deleted":conn.execute("DELETE FROM digital_products WHERE id=?",(p["id"],)) if p!=product else conn.execute("UPDATE digital_products SET delivery_type='manual_fulfill' WHERE id=?",(p["id"],))
        if change=="price":conn.execute("UPDATE digital_products SET user_price=user_price+1 WHERE id=?",(p["id"],))
        if change=="file":conn.execute("UPDATE digital_products SET file_telegram_id='' WHERE id=?",(p["id"],))
        if change=="bot":conn.execute("UPDATE digital_products SET file_bot_id=? WHERE id=?",(OTHER_BOT,p["id"]))
    page=_press(callback)
    assert "انتخاب روش پرداخت" not in page.text
    assert _select("SELECT COUNT(*) FROM payment_orders")[0]==0


def test_r057_second_insert_failure_rolls_back_staging_and_retry(product):
    import inventory_admin_ui as ui
    import inventory_import_service as staging
    page=ui.begin_digital_import(CTX,product["id"],"اول\nدوم")
    callback=_button(SimpleNamespace(markup=page.reply_markup),"v52:invok:")
    token=callback.split(":")[-1]
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_second_item BEFORE INSERT ON digital_inventory "
                     "WHEN (SELECT COUNT(*) FROM digital_inventory)>=2 BEGIN SELECT RAISE(ABORT,'second item'); END")
    ui.confirm_digital_import(CTX,token)
    assert _select("SELECT consumed_at FROM inventory_import_staging WHERE token=?",(token,))[0] is None
    assert _select("SELECT COUNT(*) FROM digital_inventory")[0]==1
    with database.get_db() as conn:conn.execute("DROP TRIGGER fail_second_item")
    result=ui.confirm_digital_import(CTX,token)
    assert result.kind=="result"
    assert _select("SELECT COUNT(*) FROM digital_inventory")[0]==3


def test_r009_other_valid_order_does_not_replace_live_draft(product):
    order,now=manual_ready(product)
    _press("v52:fulfill:"+order,actor=ROOT,role="super_admin")
    _type_as_root("برای سفارش نخست")
    before=v52_router.DEFAULT_FSM.peek(CTX,now=int(time.time())).payload.copy()
    p=dict(_select("SELECT * FROM digital_products WHERE delivery_type='manual_fulfill'"))
    second_preview=_preview(p,actor=102)
    _press(_button(second_preview,"v52:order:"),actor=102)
    second=_select("SELECT order_id FROM payment_orders WHERE actor_tg_id=102")[0]
    with database.get_db() as conn:
        conn.execute("UPDATE payment_orders SET status='accepted',received_toman=amount_toman WHERE order_id=?",(second,))
    page=_press("v52:fulfill:"+second,actor=ROOT,role="super_admin")
    assert "پیش‌نویس سفارش دیگری" in page.text
    assert v52_router.DEFAULT_FSM.peek(CTX,now=int(time.time())).payload==before
    assert _select("SELECT payload_cipher FROM goods_fulfillments WHERE order_id=?",(order,))[0] is None


def test_r150_legacy_file_without_frozen_reference_is_preserved_for_review(product):
    from goods_fulfillment import _prepare_file
    import json
    from quote_service import create_quote
    now=int(time.time())
    p=_product("file_document",file_telegram_id="current-file",file_bot_id=BOT)
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        q=create_quote(conn,actor_tg_id=OWNER,bot_id=BOT,merchant_key="root",purpose="digital_product_buy",
                       amount_toman=100,product_id=p["id"],spec={},price_edges=[],now=now)
        conn.execute("INSERT INTO payment_orders(order_id,quote_id,actor_tg_id,bot_id,merchant_key,purpose,"
                     "payment_rail,amount_toman,status,received_toman,created_at,expires_at,revision) "
                     "VALUES('legacy-file',?,?,?,'root','digital_product_buy','card_to_card',100,'accepted',100,?,?,1)",
                     (q["quote_id"],OWNER,BOT,now,now+100))
    with pytest.raises(ValueError,match="legacy"):
        _prepare_file("legacy-file",now)
    assert _select("SELECT status FROM payment_orders WHERE order_id='legacy-file'")[0]=="accepted"
    assert _select("SELECT COUNT(*) FROM goods_fulfillments")[0]==0


@pytest.mark.parametrize("field",["sold_to_tg_id","product_id"])
def test_r156_direct_service_rechecks_assignment(product,field):
    now=_buy(product);_stage(now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    value=102 if field=="sold_to_tg_id" else _product("manual_fulfill")["id"]
    with database.get_db() as conn:
        conn.execute(f"UPDATE digital_inventory SET {field}=? WHERE order_id=?",(value,order))
    seen=[]
    with pytest.raises(ValueError):
        fulfillment.fulfill_inventory(order,sender=lambda p:seen.append(p),now=now)
    assert not seen


def test_r146_same_seller_operator_and_revocation_before_complete(product):
    from test_paid_renewal_worker import _approve_card
    p=_product("manual_fulfill")
    with database.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) VALUES(991,'local-rep','Local',991,'all',1)")
        conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(991,'rep',991)")
        conn.execute("UPDATE bot_registry SET rep_id=991 WHERE bot_id=?",(OTHER_BOT,))
        conn.execute("UPDATE bank_cards SET merchant_key='rep:991' WHERE id=1")
        conn.execute("INSERT INTO rep_edges(parent_key,child_rep_id,billing_mode,active,started_at) "
                     "VALUES('root',991,'credit',1,?)",(int(time.time()),))
    page=_preview(p,bot=OTHER_BOT)
    selected=_press(_button(page,"v52:order:"),bot=OTHER_BOT)
    _,now=_approve_card(selected,bot=OTHER_BOT)
    _stage(now)
    order=_select("SELECT order_id FROM payment_orders")[0]
    claim=fulfillment.claim_manual_order(order,991,bot_id=OTHER_BOT,now=now)
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET is_active=0 WHERE id=991")
    with pytest.raises(PermissionError):
        fulfillment.complete_manual_order(order,991,"متن",bot_id=OTHER_BOT,claim_token=claim["claim_token"],now=now)
    assert _select("SELECT payload_cipher FROM goods_fulfillments")[0] is None
    with database.get_db() as conn:
        conn.execute("UPDATE representatives SET is_active=1 WHERE id=991")
    assert fulfillment.complete_manual_order(order,991,"متن",bot_id=OTHER_BOT,claim_token=claim["claim_token"],now=now)["state"]=="ready"
