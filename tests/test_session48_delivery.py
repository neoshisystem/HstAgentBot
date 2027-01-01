import asyncio,json,re
from html import unescape
from types import SimpleNamespace
import pytest
import config_delivery_ui as delivery
import internal_reporting as reporting
import profile_360

@pytest.mark.parametrize('length',[900,1024,1500])
def test_caption_and_full_uri(length):
    uri='vless://'+ 'x'*length
    photos=[];documents=[];rendered=[]
    async def photo(**kw): photos.append(kw)
    async def document(**kw): documents.append(kw)
    factory=SimpleNamespace(resolve_account_adapter=lambda _:SimpleNamespace(get_client_configs=lambda _: [{'uri':uri}]))
    result=asyncio.run(delivery.deliver_config_qr({"actor_tg_id":101,"chat_id":101,"chat_type":"private"},1,0,adapter_factory=factory,
        account_loader=lambda _: {'email':'fake'},authorizer=lambda *a:True,
        qr_factory=lambda value: rendered.append(value) or b'PNG',
        message=SimpleNamespace(reply_photo=photo,reply_document=document)))
    assert rendered==[uri] and result.status=='ok'
    assert len(photos[0]['caption'].encode('utf-16-le'))//2<=1024
    assert len(photos) == 1 and not documents and photos[0]['protect_content']
    if length >= 1024:
        # The full URI remains available without a second unsolicited send.
        callback = photos[0]['reply_markup'].inline_keyboard[0][0].callback_data
        match = re.fullmatch(r"v52:qr:1:([0-9a-f]{16}):(f_[0-9a-f]{16})", callback)
        assert match and len(callback.encode()) <= 64
        full = asyncio.run(delivery.deliver_config_qr(
            {"actor_tg_id":101,"chat_id":101,"chat_type":"private"}, 1, adapter_factory=factory,
            config_key=match[1], page_token=match[2],
            account_loader=lambda _: {'email':'fake'}, authorizer=lambda *a:True,
            message=SimpleNamespace(reply_document=document)))
        assert full.status == "document" and len(documents) == 1 and len(photos) == 1
        assert documents[0]["protect_content"] and documents[0]["document"].getvalue() == uri.encode()


def test_capacity_fallback():
    from qrcode.exceptions import DataOverflowError
    docs=[]
    async def document(**kw): docs.append(kw)
    def overflow(_): raise DataOverflowError()
    factory=SimpleNamespace(resolve_account_adapter=lambda _:SimpleNamespace(get_client_configs=lambda _: [{'uri':'vless://full'}]))
    result=asyncio.run(delivery.deliver_config_qr({"actor_tg_id":101,"chat_id":101,"chat_type":"private"},1,0,adapter_factory=factory,
        account_loader=lambda _: {'email':'fake'},authorizer=lambda *a:True,qr_factory=overflow,
        message=SimpleNamespace(reply_document=document)))
    assert result.status=='document' and result.qr_data is None and result.image is None
    assert docs[0]['document'].getvalue()==b'vless://full'


def test_report_balanced(monkeypatch):
    queued=[]
    monkeypatch.setattr(reporting,'_queue',lambda *a,**kw: queued.append(json.loads(kw['resource_id'])) or {'ok':True})
    text='<b>'+('A &amp; B '*45)+'</b>'
    reporting.send_telegram_message(None,text,parse_mode='HTML')
    assert queued
    for p in queued:
        assert p['text'].startswith('<b>') and p['text'].endswith('</b>')
        assert len(json.dumps(p,ensure_ascii=False,sort_keys=True,separators=(',',':')))<=240
    visible=lambda s:unescape(re.sub('<[^>]*>','',s))
    assert ''.join(visible(p['text']) for p in queued)==visible(text)


def test_escape_visible_roundtrip():
    raw='path\\name `tick` _value*'
    decode=lambda s:re.sub(r'\\([\\`_*\[])',r'\1',s)
    assert decode(profile_360.escape_markdown(raw))==raw
    assert decode(profile_360.escape_markdown_code(raw))==raw

@pytest.mark.parametrize('actor,chat,allowed',[(101,'private',True),(102,'private',False),(101,'group',False)])
def test_real_profile_callback(tmp_path,monkeypatch,actor,chat,allowed):
    from test_v52_profile_actions_ui import _prepared
    import rep_bot
    with _prepared(tmp_path,monkeypatch) as (ui,service,database,attempts,sentinel):
        monkeypatch.setattr(rep_bot,'database',database)
        created=ui.begin_create({'actor_tg_id':101,'persona':'user','chat_type':'private'},303,name='Fake',now=1800000001)
        photos=[];links=[];renders=[]
        original=ui.show_link
        def show_link(*args,**kw):
            result=original(*args,**kw);links.append(result['link']);return result
        monkeypatch.setattr(ui,'show_link',show_link)
        make=ui.qrcode.make
        monkeypatch.setattr(ui.qrcode,'make',lambda value: renders.append(value) or make(value))
        async def photo(**kw):photos.append(kw['photo'].getvalue())
        async def edit(*a,**kw):pass
        async def answer(*a,**kw):pass
        query=SimpleNamespace(data=f'v52:pqr:{created.profile_id}',message=SimpleNamespace(reply_photo=photo),edit_message_text=edit,answer=answer)
        update=SimpleNamespace(callback_query=query,effective_user=SimpleNamespace(id=actor),effective_chat=SimpleNamespace(id=actor if chat=='private' else -51,type=chat))
        context=SimpleNamespace(bot=SimpleNamespace(id=9001),bot_data={},user_data={})
        assert asyncio.run(rep_bot._dispatch_v52_callback(update,context,role='user'))
        if allowed:
            assert photos[0].startswith(b'\x89PNG') and len(photos)==1
            assert len(links)==1 and renders==links
        else: assert not photos and not renders

@pytest.mark.parametrize('size',[1024,1025])
def test_exact_caption_boundary(size):
    photos, docs = [], []
    async def photo(**kw): photos.append(kw)
    async def document(**kw): docs.append(kw)
    item = {'uri': 'vless://full📱'}
    factory = SimpleNamespace(resolve_account_adapter=lambda _: SimpleNamespace(get_client_configs=lambda _: [item]))
    def send():
        asyncio.run(delivery.deliver_config_qr(
            {"actor_tg_id":101,"chat_id":101,"chat_type":"private"}, 1, 0, adapter_factory=factory,
            account_loader=lambda _: {"email":"fake"}, authorizer=lambda *a:True, qr_factory=lambda _:b'PNG',
            message=SimpleNamespace(reply_photo=photo, reply_document=document)))
    send()
    base = len(photos.pop()['caption'].encode('utf-16-le')) // 2
    item['uri'] += 'x' * (size - base)
    send()
    assert len(photos) == 1 and not docs and photos[0]['protect_content']
    caption = photos[0]['caption']
    assert len(caption.encode('utf-16-le')) // 2 <= 1024
    assert (item['uri'] in caption) == (size == 1024)
    buttons = [b.callback_data for row in photos[0]['reply_markup'].inline_keyboard for b in row]
    assert "v52:allcfg:1" not in buttons
    assert any(":f_" in (cb or "") for cb in buttons) == (size > 1024)


def test_nested_html_and_literal_slashes(monkeypatch):
    from html.parser import HTMLParser
    queued=[]
    monkeypatch.setattr(reporting,'_queue',lambda *a,**kw:queued.append(json.loads(kw['resource_id'])) or {'ok':True})
    text='<b><i>'+('\\ &amp; &#128512; '*100)+'</i></b>'
    reporting.send_telegram_message(None,text,parse_mode='HTML')
    class Reader(HTMLParser):
        def __init__(self):super().__init__();self.stack=[];self.text=''
        def handle_starttag(self,t,a):self.stack.append(t)
        def handle_endtag(self,t):assert self.stack.pop()==t
        def handle_data(self,t):self.text+=t
    full=Reader();full.feed(text)
    visible=''
    for p in queued:
        reader=Reader();reader.feed(p['text']);assert not reader.stack
        assert len(json.dumps(p,ensure_ascii=False,sort_keys=True,separators=(',',':')))<=240
        visible+=reader.text
    assert visible==full.text
