"""Session44: actual callback/text routes with isolated database and panel fixtures."""
import asyncio,json,time
from types import SimpleNamespace
import pytest
import database,rep_bot,internal_panel_compat as compat,paid_renewal
from test_callback_confirmations import db,BOT,OTHER_BOT,OWNER,_press,_button,_select
from test_paid_renewal_worker import panel,_addon_preview
from test_paid_purchase_worker import purchase_panel
from test_wallet_checkout_worker import _fund,_confirm_button,_quote_amount
from test_v52_bugfix_s51 import s51,make_update,make_context


def test_r016_menu_wallet_replay(purchase_panel):
    menu=_press('v52:shop')
    pricing=_press(_button(menu,'v52:buy:20gb_30d:9'))
    _fund(_quote_amount())
    ok=_confirm_button(pricing)
    one,two=_press(ok),_press(ok)
    order=_select('SELECT * FROM payment_orders')
    from checkout_ui import public_reference
    reference = public_reference('S', order['order_id'])
    assert reference in one.text and reference in two.text
    assert _select('SELECT count(*) FROM payment_orders')[0]==1
    paid_renewal.process_pending();paid_renewal.process_pending()
    assert purchase_panel.writes==1
    assert _select("SELECT count(*) FROM financial_ledger WHERE transaction_type='debit'")[0]==1


def test_r019_selected_panel(purchase_panel):
    page=_press('v52:buy:20gb_30d:9')
    assert 'Fixture' in page.text
    quote=_select('SELECT * FROM quotes')
    assert quote['panel_id']==9
    _press(_button(page,'v52:order:'))
    assert _select('SELECT panel_id FROM capacity_reservations')[0]==9
    assert _select('SELECT q.panel_id FROM payment_orders o JOIN quotes q USING(quote_id)')[0]==9


def test_r028_seller_menu_quote_order(purchase_panel):
    from pricing_service import price_chain
    with database.get_db() as c:
        c.execute('UPDATE bot_registry SET rep_id=202 WHERE bot_id=?',(OTHER_BOT,))
        c.execute("INSERT INTO rep_edges(id,parent_key,child_rep_id,billing_mode,started_at) VALUES(81,'root',202,'credit',0)")
        c.execute("UPDATE bank_cards SET merchant_key='rep:202' WHERE id=1")
        expected=price_chain(c,plan_code='20gb_30d',seller_key='rep:202',buyer_tg_id=OWNER,now=int(time.time()))['amount_toman']
    menu=_press('v52:shop',bot=OTHER_BOT)
    assert f'{expected:,}' in menu.text
    page=_press(_button(menu,'v52:buy:20gb_30d:9'),bot=OTHER_BOT)
    q=_select('SELECT * FROM quotes')
    assert (q['bot_id'],q['merchant_key'],q['amount_toman'])==(OTHER_BOT,'rep:202',expected)
    _press(_button(page,'v52:order:'),bot=OTHER_BOT)
    o=_select('SELECT * FROM payment_orders')
    assert (o['bot_id'],o['merchant_key'])==(OTHER_BOT,'rep:202')

@pytest.mark.parametrize('kind,amount',[('gib',3),('day',7)])
def test_r064_menu_to_order(panel,kind,amount):
    page=_addon_preview(kind,amount)
    q=_select('SELECT * FROM quotes');spec=json.loads(q['spec_json'])['spec']
    _press(_button(page,'v52:order:'))
    o=_select('SELECT * FROM payment_orders')
    assert tuple(_select('SELECT q.account_id,q.panel_id FROM payment_orders o JOIN quotes q USING(quote_id)'))==(303,9)
    assert json.loads(_select('SELECT q.spec_json FROM payment_orders o JOIN quotes q USING(quote_id)')[0])['spec']==spec
    assert spec['add_bytes' if kind=='gib' else 'add_days']==(amount*1024**3 if kind=='gib' else amount)


def test_r161_periodic_expiry(purchase_panel):
    page=_press('v52:buy:20gb_30d');_press(_button(page,'v52:order:'))
    o=_select('SELECT * FROM payment_orders')
    paid_renewal.process_pending(clock=lambda:o['expires_at']+1)
    assert _select('SELECT status FROM payment_orders')[0]=='expired'
    assert _select('SELECT state FROM capacity_reservations')[0]=='released'

@pytest.mark.parametrize('text',['اکانت جدید ۲۰ گیگ','اکانت جدید ۳۰ روز','تمدید ۲۰ گیگ','تمدید ۳۰ روز'])
def test_r198_incomplete_before_panel(s51,monkeypatch,text):
    import importlib.util
    from pathlib import Path
    loader=importlib.util.spec_from_file_location('s44_real_nlp',Path(rep_bot.__file__).with_name('nlp_matcher.py'))
    nlp=importlib.util.module_from_spec(loader);loader.loader.exec_module(nlp)
    nlp.xui_manager=compat
    monkeypatch.setattr(rep_bot,'nlp_matcher',nlp)
    monkeypatch.setattr(rep_bot,'_persona_aware_role',lambda *args:('super_admin',None))
    def blocked(*a,**k):pytest.fail('panel lookup must not precede input validation')
    monkeypatch.setattr(rep_bot.xui_manager,'inspect_client',blocked)
    update,_,message=make_update(text=text)
    update.message.reply_to_message=None
    asyncio.run(rep_bot.handle_message(update,make_context()))
    assert message.replies
    assert 'حجم' in message.replies[-1][0] and 'مدت' in message.replies[-1][0]
    assert message.replies[-1][1].get('reply_markup') is not None

@pytest.mark.parametrize('text',['-20 گیگ 30 روز','−۲۰ گیگ ۳۰ روز','-٢٠ گیگ ٣٠ روز','20 گیگ -30 روز','20 گیگ 2.5 روز','20 گیگ ۲٫۵ روز','20 گیگ 30 روز 40 روز','20 گیگ 30 گیگ 40 روز'])
def test_r199_invalid_terms(text):
    gb,days=compat.parse_package_terms(text)
    assert gb is None or days is None


def test_r199_positive_terms():assert compat.parse_package_terms('۲۰٫۵ گیگ ۳۰ روز')==(20.5,30)


def test_r161_expiry_receipt_race(purchase_panel):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from payment_service import create_card_attempt,submit_receipt
    page=_press('v52:buy:20gb_30d');_press(_button(page,'v52:order:'))
    o=_select('SELECT * FROM payment_orders');expiry=o['expires_at']
    with database.get_db() as c:
        attempt=create_card_attempt(c,order_id=o['order_id'],actor_tg_id=OWNER,bot_id=BOT,now=expiry-100)
    gate=Barrier(2)
    def expire():
        gate.wait(timeout=5)
        paid_renewal.process_pending(clock=lambda:expiry+1)
    def submit():
        gate.wait(timeout=5)
        with database.get_db() as c:
            return submit_receipt(c,attempt_id=attempt['attempt_id'],actor_tg_id=OWNER,bot_id=BOT,
                amount_toman=o['amount_toman'],receipt_photo_id='synthetic-race',now=expiry-1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a,b=pool.submit(expire),pool.submit(submit);a.result(timeout=10);b.result(timeout=10)
    assert _select('SELECT status FROM payment_orders')[0] in ('pending_review','expired')
    assert _select('SELECT count(*) FROM payment_receipts')[0]==1
    assert _select('SELECT count(*) FROM financial_ledger')[0]==0
    assert purchase_panel.writes==0
    paid_renewal.process_pending(clock=lambda:expiry+2)
    if _select('SELECT status FROM payment_orders')[0]=='pending_review':
        assert _select('SELECT state FROM capacity_reservations')[0]=='active'


def test_r016_real_user_buy_button(purchase_panel,monkeypatch):
    import user_portal
    monkeypatch.setattr(user_portal,'_v52_ui_enabled',lambda:True)
    keyboard=user_portal.build_user_portal_keyboard()
    buy=next(b for row in keyboard.inline_keyboard for b in row if b.callback_data=='v52:service')
    assert buy.text=='🛒 خرید سرویس'
    menu=_press(buy.callback_data)
    page=_press(_button(menu,'v52:buy:20gb_30d:9'))
    assert _button(page,'v52:order:')
