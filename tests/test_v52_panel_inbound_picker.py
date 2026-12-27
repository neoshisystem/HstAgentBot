"""Regression through actual callback dispatch; real disposable SQLite, no network."""
import asyncio
import json
import socket

import pytest
import database
import panel_inbound_picker as picker
import rep_bot
from rep_bot import xui_manager
from test_v52_bugfix_s51 import s51, make_update, make_context, _callbacks, FakeBot

@pytest.fixture(autouse=True)
def isolation(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("network forbidden")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)

@pytest.fixture
def env(s51, monkeypatch):
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET default_inbound_ids_json='[7,9]',revision=11 WHERE id=1")
    rows = [{"id": i, "enable": i != 2, "protocol": "fixture", "remark": "synthetic"}
            for i in range(1, 26)]
    calls = []
    def list_inbounds(panel_id):
        calls.append(panel_id)
        return {"state": "found", "panel_id": panel_id, "inbounds": rows}
    monkeypatch.setattr(xui_manager, "list_panel_inbounds", list_inbounds)
    return make_context(), rows, calls

def read():
    with database.get_db() as conn:
        row=conn.execute("SELECT default_inbound_ids_json,revision FROM panels WHERE id=1").fetchone()
        return json.loads(row[0]),row[1]

def click(ctx, callback, *, group=False, role="super_admin", actor=None):
    update,query,_=make_update(data=callback,user_id=actor)
    if group:
        update.effective_chat.type="supergroup"
        update.effective_chat.id=-1000000000199
    assert asyncio.run(rep_bot._dispatch_v52_callback(update,ctx,role=role))
    return query

def buttons(query):
    return _callbacks(query.edits[-1][1]["reply_markup"])

def action(query, suffix):
    return next(b for b in buttons(query) if b.startswith("v52:panelpick:") and b.endswith(":"+suffix))

def start(ctx):
    return click(ctx,"v52:panelinbound:1")

def test_multi_and_page_confirmation(env):
    ctx,rows,calls=env
    q=start(ctx)
    assert "غیرفعال" in q.edits[-1][0]
    assert not any(b.endswith(":add:2") for b in buttons(q))
    assert read()==([7,9],11)
    assert all(len(b.encode())<=64 for b in buttons(q))
    q=click(ctx,action(q,"page:1"))
    q=click(ctx,action(q,"add:21"))
    assert read()==([7,9],11)
    q=click(ctx,action(q,"page:0"))
    q=click(ctx,action(q,"del:7"))
    confirm=action(q,"save")
    assert read()==([7,9],11)
    click(ctx,confirm)
    assert read()==([9,21],12)
    assert calls==[1,1]
    click(ctx,confirm)
    assert read()==([9,21],12)
    assert calls==[1,1]

@pytest.mark.parametrize("op",["add:999","add:2","del:5","page:9"])
def test_forged_action_never_writes(env,op):
    ctx,rows,calls=env
    start(ctx)
    nonce=ctx.user_data[picker.KEY]["nonce"]
    click(ctx,f"v52:panelpick:{nonce}:{op}")
    assert read()==([7,9],11)
    assert calls==[1]

@pytest.mark.parametrize("group,actor,role",[(True,None,"super_admin"),(False,1234,"super_admin"),(False,None,"end_user")])
def test_root_private_only(env,group,actor,role):
    ctx,rows,calls=env
    click(ctx,"v52:panelinbound:1",group=group,actor=actor,role=role)
    assert read()==([7,9],11)
    assert not calls

@pytest.mark.parametrize("group",[False,True])
def test_legacy_rejected(env,group):
    ctx,rows,calls=env
    click(ctx,"v52:panelsetinbound:1:999",group=group)
    assert read()==([7,9],11)
    assert not calls

def test_cancel_invalidates(env):
    ctx,rows,calls=env
    q=start(ctx)
    q=click(ctx,action(q,"add:3"))
    old=action(q,"save")
    click(ctx,action(q,"cancel"))
    click(ctx,old)
    assert read()==([7,9],11)
    assert calls==[1]

def test_foreign_bot_and_expired(env):
    ctx,rows,calls=env
    q=start(ctx)
    confirm=action(q,"save")
    ctx.bot=FakeBot(bot_id=999)
    click(ctx,confirm)
    assert read()==([7,9],11)
    ctx.bot=FakeBot()
    ctx.user_data[picker.KEY]["expires"]=0
    click(ctx,confirm)
    assert read()==([7,9],11)
    assert calls==[1]

def test_stale_nonce_after_edit(env):
    ctx,rows,calls=env
    q=start(ctx)
    old=action(q,"save")
    q=click(ctx,action(q,"add:3"))
    click(ctx,old)
    assert read()==([7,9],11)
    click(ctx,action(q,"save"))
    assert read()==([7,9,3],12)

def test_discovery_drift(env):
    ctx,rows,calls=env
    q=start(ctx)
    q=click(ctx,action(q,"add:3"))
    rows[2]["enable"]=False
    click(ctx,action(q,"save"))
    assert read()==([7,9],11)
    assert calls==[1,1]

def test_cas_other_edit(env):
    ctx,rows,calls=env
    q=start(ctx)
    with database.get_db() as conn:
        conn.execute("UPDATE panels SET revision=revision+1,default_inbound_ids_json='[5]' WHERE id=1")
    click(ctx,action(q,"save"))
    assert read()==([5],12)

def test_existing_unavailable_requires_explicit_removal(env):
    ctx,rows,calls=env
    rows[:]=[r for r in rows if r["id"]!=7]
    q=start(ctx)
    assert not any(b.endswith(":save") for b in buttons(q))
    q=click(ctx,action(q,"del:7"))
    click(ctx,action(q,"save"))
    assert read()==([9],12)

def test_explicit_clear(env):
    ctx,rows,calls=env
    q=start(ctx)
    q=click(ctx,action(q,"del:7"))
    q=click(ctx,action(q,"del:9"))
    assert "اولین inbound" in q.edits[-1][0]
    click(ctx,action(q,"save"))
    assert read()==([],12)

def test_duplicate_ids_rejected(env):
    ctx,rows,calls=env
    rows.append(dict(rows[0]))
    q=start(ctx)
    assert not any(b.endswith(":save") for b in buttons(q))
    assert read()==([7,9],11)

def test_home_invalidates(env):
    ctx,rows,calls=env
    q=start(ctx)
    save=action(q,"save")
    click(ctx,"v52:home:admin")
    assert picker.KEY not in ctx.user_data
    click(ctx,save)
    assert read()==([7,9],11)

def test_inconsistent_panel_identity_rejected(env,monkeypatch):
    ctx,rows,calls=env
    monkeypatch.setattr(xui_manager,"list_panel_inbounds",
                        lambda panel: {"state":"found","panel_id":panel+1,"inbounds":rows})
    q=start(ctx)
    assert not any(b.endswith(":save") for b in buttons(q))
    assert read()==([7,9],11)

def test_navigation_during_confirmation_aborts(env,monkeypatch):
    ctx,rows,calls=env
    q=start(ctx)
    q=click(ctx,action(q,"add:3"))
    callback=action(q,"save")
    async def scenario():
        import threading
        entered,release=threading.Event(),threading.Event()
        def paused(panel_id):
            entered.set()
            assert release.wait(5)
            return {"state":"found","panel_id":panel_id,"inbounds":rows}
        monkeypatch.setattr(xui_manager,"list_panel_inbounds",paused)
        u,query,_=make_update(data=callback)
        task=asyncio.create_task(rep_bot._dispatch_v52_callback(u,ctx,role="super_admin"))
        assert await asyncio.to_thread(entered.wait,5)
        home,_,_=make_update(data="v52:home:admin")
        await rep_bot._dispatch_v52_callback(home,ctx,role="super_admin")
        release.set()
        await task
    asyncio.run(scenario())
    assert read()==([7,9],11)
