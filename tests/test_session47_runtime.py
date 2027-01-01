"""Registry reconciliation and pending-card recovery, no Telegram transport."""
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import pytest
import multi_bot_runtime as m,bot_registry_service as registry,database
from crypto_store import encrypt_secret
from test_callback_confirmations import db,ROOT,BOT,OTHER_BOT,_press,_button,_select

class Updater:
    def __init__(self,app):self.app=app;self.running=False;self.fail_stop=False
    async def start_polling(self,**kw):
        self.app.events.append(('poll',asyncio.get_running_loop()));self.running=True
        if self.app.fail_start:raise RuntimeError('synthetic partial start')
    async def stop(self):
        self.app.events.append(('updater.stop',asyncio.get_running_loop()))
        if self.fail_stop:raise RuntimeError('synthetic stop')
        self.running=False

class App:
    def __init__(self,token):
        self.bot=SimpleNamespace(id=int(token.split(':')[0]), set_my_commands=AsyncMock(return_value=True),
                                 set_chat_menu_button=AsyncMock(return_value=True),
                                 get_my_commands=AsyncMock(return_value=()), get_chat_menu_button=AsyncMock())
        self.bot_data={};self.user_data={};self.handlers=[]
        self.running=False;self.updater=Updater(self);self.events=[];self.fail_start=False;self.fail_shutdown=False
    async def initialize(self):self.events.append(('initialize',asyncio.get_running_loop()))
    async def start(self):self.events.append(('start',asyncio.get_running_loop()));self.running=True
    async def stop(self):self.events.append(('stop',asyncio.get_running_loop()));self.running=False
    async def shutdown(self):
        self.events.append(('shutdown',asyncio.get_running_loop()))
        if self.fail_shutdown:raise RuntimeError('synthetic shutdown')
    def add_handler(self,h):self.handlers.append(h)

@pytest.fixture(autouse=True)
def isolated(db):
    m._ACTIVE.clear()
    with database.get_db() as c:
        c.execute("UPDATE bot_registry SET token_cipher=? WHERE bot_id=?",(encrypt_secret(str(BOT)+':synthetic','hstagent/columns/v1'),BOT))
        c.execute('UPDATE bot_registry SET status=\'disabled\' WHERE bot_id<>?',(BOT,))
    yield
    m._ACTIVE.clear()


def test_r026_disabled_is_stopped():
    async def exercise():
        made=[]
        def factory(token):a=App(token);made.append(a);return a
        with database.get_db() as c:
            args=dict(database=database,scheduler=object(),handler_factory=lambda *a:['handler'],application_factory=factory)
            state=await m.run_registered_bots(c,**args)
            c.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id=?",(BOT,));c.commit()
            await m.run_registered_bots(c,**args)
            assert made[0].updater.running is False
            await m.stop_registered_bots(state)
    asyncio.run(exercise())


def test_r026_failed_cleanup_retains_application():
    async def exercise():
        made=[]
        def factory(token):
            a=App(token);a.fail_start=True;a.updater.fail_stop=True;made.append(a);return a
        with database.get_db() as c:
            args=dict(database=database,scheduler=object(),handler_factory=lambda *a:[],application_factory=factory)
            await m.run_registered_bots(c,**args)
            state=await m.run_registered_bots(c,**args)
            assert len(made)==1
            made[0].updater.fail_stop=False
            await m.stop_registered_bots(state)
    asyncio.run(exercise())

@pytest.mark.parametrize('primary',[False,True])
def test_r200_pending_card_offers_fresh_preview(primary):
    with database.get_db() as c:
        if primary:c.execute('UPDATE bot_registry SET is_primary=0 WHERE bot_id=?',(BOT,))
        c.execute("INSERT INTO bot_registry(bot_id,rep_id,is_primary,token_cipher,username,status,revision) VALUES(9010,?, ?,?,'cached_identity','pending',1)",(None if primary else 202,int(primary),encrypt_secret('9010:synthetic','hstagent/columns/v1')))
    page=_press('v52:bot:view:9010',actor=ROOT,role='super_admin')
    recovery=_button(page,'v52:bot:pending:')
    preview=_press(recovery,actor=ROOT,role='super_admin')
    assert _button(preview,'v52:ok:')
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'


def pending(*, primary=False):
    with database.get_db() as c:
        if primary:
            c.execute('UPDATE bot_registry SET is_primary=0 WHERE bot_id=?', (BOT,))
        c.execute("INSERT INTO bot_registry(bot_id,rep_id,is_primary,token_cipher,username,status,revision) VALUES(9010,?,?,?,'cached_identity','pending',1)",
                  (None if primary else 202, int(primary), encrypt_secret('9010:synthetic','hstagent/columns/v1')))


def recover(*, now=100, ttl_seconds=300):
    with database.get_db() as c:
        return registry.prepare_pending_activation(
            c, actor_tg_id=ROOT, bot_id=9010, source_bot_id=BOT, chat_id=ROOT,
            chat_type='private', now=now, ttl_seconds=ttl_seconds)


def confirm(preview, **overrides):
    args = dict(actor_tg_id=ROOT, bot_id=9010, source_bot_id=BOT, chat_id=ROOT,
                chat_type='private', nonce=preview['confirmation']['nonce'], now=101)
    args.update(overrides)
    with database.get_db() as c:
        return registry.activate_bot(c, **args)


def runtime_args(factory, scheduler=None, **extra):
    return dict(database=database, scheduler=scheduler or object(),
                handler_factory=lambda *a: ['handler'], application_factory=factory, **extra)


def test_r026_current_credential_and_status_serialized_with_workers():
    import runtime_workers
    async def exercise():
        made, worker_events = [], []
        scheduler = object()
        async def idle():
            await asyncio.Event().wait()
        def factory(token):
            a = App(token); made.append(a); return a
        def start(a, bot_id):
            worker_events.append(('start', a, asyncio.get_running_loop()))
            runtime_workers.start(a, [('fake-worker', idle)])
        async def stop(a):
            worker_events.append(('stop', a, asyncio.get_running_loop()))
            await runtime_workers.stop(a)
        args = runtime_args(factory, scheduler, worker_start=start, worker_stop=stop)
        with database.get_db() as c:
            first, second = await asyncio.gather(m.run_registered_bots(c, **args), m.run_registered_bots(c, **args))
            assert len(made) == 1 and first['applications'][BOT] is second['applications'][BOT]
            old_tasks = list(made[0].bot_data[runtime_workers.KEY]['tasks'])
            c.execute('UPDATE bot_registry SET token_cipher=? WHERE bot_id=?',
                      (encrypt_secret(str(BOT)+':rotated','hstagent/columns/v1'),BOT)); c.commit()
            third = await m.run_registered_bots(c, **args)
            assert len(made) == 2 and all(t.done() for t in old_tasks)
            assert [e[0] for e in worker_events] == ['start','stop','start']
            assert all(a.bot_data['scheduler'] is scheduler for a in made)
            assert all(a.handlers == ['handler'] for a in made)
            c.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id=?", (BOT,)); c.commit()
            final = await m.run_registered_bots(c, **args)
            assert final['applications'] == {} and not m._ACTIVE
            assert worker_events[-1][0] == 'stop'
            assert all(loop is asyncio.get_running_loop() for a in made for _, loop in a.events)
            assert all(e[2] is asyncio.get_running_loop() for e in worker_events)
    asyncio.run(exercise())


@pytest.mark.parametrize('phase', ['initialize','start','poll','handlers','identity','workers'])
def test_r026_partial_start_cleanup(phase):
    async def exercise():
        made = []
        async def fail():
            raise RuntimeError('synthetic phase failure')
        def factory(token):
            a = App(token); made.append(a)
            if phase == 'initialize': a.initialize = fail
            if phase == 'start':
                async def partial_start():
                    a.running = True
                    await fail()
                a.start = partial_start
            if phase == 'poll': a.fail_start = True
            if phase == 'identity': a.bot.id = 8888
            return a
        def handlers(a, bot_id):
            if phase == 'handlers': raise RuntimeError('synthetic handler failure')
            return ['handler']
        worker_stops = []
        def workers(a, bot_id):
            if phase == 'workers': raise RuntimeError('synthetic worker failure')
        async def stop_workers(a): worker_stops.append(a)
        args = runtime_args(factory, worker_start=workers, worker_stop=stop_workers)
        args['handler_factory'] = handlers
        with database.get_db() as c:
            state = await m.run_registered_bots(c, **args)
        assert state['failed_bot_ids'] == [BOT] and not state['applications']
        assert not made[0].updater.running and not made[0].running and not m._ACTIVE
        assert made[0].events[-1][0] == 'shutdown'
        if phase == 'identity': assert not any(e[0] == 'poll' for e in made[0].events)
        if phase == 'workers': assert worker_stops == made
    asyncio.run(exercise())


@pytest.mark.parametrize('phase', ['updater','application','shutdown','workers'])
def test_r026_stop_failure_keeps_owner_until_retry(phase):
    async def exercise():
        made, fail = [], [False]
        async def failure(): raise RuntimeError('synthetic stop failure')
        def factory(token):
            a = App(token); made.append(a); return a
        async def stop_workers(a):
            if fail[0] and phase == 'workers': await failure()
        args = runtime_args(factory, worker_start=lambda *a: None, worker_stop=stop_workers)
        with database.get_db() as c:
            state = await m.run_registered_bots(c, **args)
            old = made[0]; fail[0] = True
            original = old.stop
            if phase == 'updater': old.updater.fail_stop = True
            if phase == 'application': old.stop = failure
            if phase == 'shutdown': old.fail_shutdown = True
            c.execute('UPDATE bot_registry SET token_cipher=? WHERE bot_id=?',
                      (encrypt_secret(str(BOT)+':new','hstagent/columns/v1'), BOT)); c.commit()
            for _ in range(2):
                state = await m.run_registered_bots(c, **args)
                assert state['failed_bot_ids'] == [BOT] and len(made) == 1
                assert m._ACTIVE[BOT]['application'] is old
            fail[0] = False; old.updater.fail_stop = False; old.stop = original; old.fail_shutdown = False
            state = await m.run_registered_bots(c, **args)
            assert len(made) == 2 and state['applications'][BOT] is made[1]
            await m.stop_registered_bots(state)
            assert not m._ACTIVE
    asyncio.run(exercise())


def test_r026_failed_start_cleanup_retry_then_success():
    async def exercise():
        made=[]
        def factory(token):
            a=App(token); made.append(a)
            if len(made)==1: a.fail_start=True; a.updater.fail_stop=True
            return a
        with database.get_db() as c:
            args=runtime_args(factory)
            await m.run_registered_bots(c, **args)
            await m.run_registered_bots(c, **args)
            assert len(made)==1
            made[0].updater.fail_stop=False
            state=await m.run_registered_bots(c, **args)
            assert len(made)==2 and state['started_bot_ids']==[BOT]
            await m.stop_registered_bots(state)
    asyncio.run(exercise())


def test_r026_cancellation_keeps_cleanup_owned():
    async def exercise():
        entered = asyncio.Event(); made=[]
        def factory(token):
            a=App(token); made.append(a)
            async def partial():
                a.running=True; entered.set(); await asyncio.Event().wait()
            a.start=partial; a.fail_shutdown=True
            return a
        state={}
        with database.get_db() as c:
            task=asyncio.create_task(m.run_registered_bots(c, runtime=state, **runtime_args(factory)))
            await entered.wait(); task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            assert m._ACTIVE[BOT]['application'] is made[0] and BOT in state['records']
            made[0].fail_shutdown=False
            result=await m.stop_registered_bots(state)
            assert not result['failed'] and not m._ACTIVE
    asyncio.run(exercise())


@pytest.mark.parametrize('primary', [False, True])
def test_r200_preview_uses_cached_identity_and_preserves_encrypted_value(monkeypatch, primary):
    import telegram
    async def forbidden(*args, **kwargs): raise AssertionError('recovery must not call getMe')
    monkeypatch.setattr(telegram.Bot, 'get_me', forbidden)
    pending(primary=primary)
    before=_select('SELECT token_cipher FROM bot_registry WHERE bot_id=9010')[0]
    p=recover()
    assert p['username']=='cached_identity' and p['is_primary']==primary
    assert 'synthetic' not in str(p)
    assert _select('SELECT token_cipher FROM bot_registry WHERE bot_id=9010')[0]==before
    page=_press('v52:bot:pending:9010',actor=ROOT,role='super_admin')
    assert 'cached_identity' in page.text
    callback=_button(page,'v52:ok:')
    _press(callback,actor=ROOT,role='super_admin')
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='active'


def test_r200_second_preview_expires_previous_even_at_same_time():
    pending(); old=recover(); fresh=recover()
    assert old['revision']+1==fresh['revision']
    with pytest.raises(registry.BotRegistryError): confirm(old)
    assert confirm(fresh)['replayed'] is False
    assert confirm(fresh)['replayed'] is True
    assert _select('SELECT revision FROM bot_registry WHERE bot_id=9010')[0]==fresh['revision']+1


@pytest.mark.parametrize('change', [dict(actor_tg_id=102), dict(source_bot_id=OTHER_BOT),
                                   dict(chat_type='group'), dict(chat_id=-51),dict(now=400)])
def test_r200_binding_or_expiry_rejected_without_consuming(change):
    pending(); p=recover()
    with pytest.raises(registry.BotRegistryError): confirm(p, **change)
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'
    assert _select('SELECT consumed_at FROM action_confirmations WHERE nonce=?', (p['confirmation']['nonce'],))[0] is None


@pytest.mark.parametrize('stage',['preview','confirm'])
def test_r200_inactive_representative_rejected(stage):
    pending(); p=recover() if stage=='confirm' else None
    with database.get_db() as c: c.execute('UPDATE representatives SET is_active=0 WHERE id=202')
    with pytest.raises(registry.BotRegistryError):
        confirm(p) if p else recover()
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'


@pytest.mark.parametrize('field,value',[('username','changed'),('token_cipher','new'),('rep_id',None)])
def test_r200_snapshot_changed_without_revision_rejected(field,value):
    pending(); p=recover()
    if field=='token_cipher': value=encrypt_secret('9010:changed','hstagent/columns/v1')
    with database.get_db() as c: c.execute(f'UPDATE bot_registry SET {field}=? WHERE bot_id=9010',(value,))
    with pytest.raises(registry.BotRegistryError): confirm(p)
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'


def test_r200_concurrent_preview_and_confirm_only_one_transition():
    from threading import Barrier
    pending()
    barrier=Barrier(2)
    def prepare(_): barrier.wait(); return recover()
    with ThreadPoolExecutor(2) as pool: previews=list(pool.map(prepare,range(2)))
    old,fresh=sorted(previews,key=lambda p:p['revision'])
    with pytest.raises(registry.BotRegistryError): confirm(old)
    with database.get_db() as c:
        c.execute('CREATE TABLE activation_events(bot_id INTEGER)')
        c.execute("CREATE TRIGGER activation_event AFTER UPDATE OF status ON bot_registry WHEN OLD.status='pending' AND NEW.status='active' BEGIN INSERT INTO activation_events VALUES(NEW.bot_id); END")
    barrier=Barrier(2)
    def apply(_): barrier.wait(); return confirm(fresh)
    with ThreadPoolExecutor(2) as pool: results=list(pool.map(apply,range(2)))
    assert sorted(r['replayed'] for r in results)==[False,True]
    assert _select('SELECT COUNT(*) FROM activation_events')[0]==1


def test_r200_real_callback_bindings_cancel_and_recovery_to_runtime(monkeypatch):
    import telegram
    async def forbidden(*args, **kwargs): raise AssertionError('no fresh getMe preview')
    monkeypatch.setattr(telegram.Bot,'get_me',forbidden)
    pending()
    page=_press('v52:bot:pending:9010',actor=ROOT,role='super_admin')
    yes=_button(page,'v52:ok:')
    for actor,bot,chat in [(102,BOT,'private'),(ROOT,OTHER_BOT,'private'),(ROOT,BOT,'group')]:
        _press(yes,actor=actor,bot=bot,chat_type=chat,role='super_admin')
        assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'
    _press(_button(page,'v52:no:'),actor=ROOT,role='super_admin')
    _press(yes,actor=ROOT,role='super_admin')
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'
    fresh=_press('v52:bot:pending:9010',actor=ROOT,role='super_admin')
    yes=_button(fresh,'v52:ok:')
    _press(yes,actor=ROOT,role='super_admin'); _press(yes,actor=ROOT,role='super_admin')
    made=[]
    def factory(token): a=App(token); made.append(a); return a
    async def exercise():
        with database.get_db() as c:
            args=runtime_args(factory)
            state=await m.run_registered_bots(c,**args)
            assert state['started_bot_ids']==[BOT,9010]
            again=await m.run_registered_bots(c,**args)
            assert again['applications'][9010] is state['applications'][9010] and len(made)==2
            await m.stop_registered_bots(again)
    asyncio.run(exercise())


def test_r026_runner_reconciles_every_five_seconds_with_real_handlers_and_workers(monkeypatch):
    import rep_bot,runtime_workers
    made=[]; worker_events=[]; sleeps=[]
    real_run=m.run_registered_bots
    def factory(token):
        a=App(token)
        a.add_error_handler=lambda h: None
        if not made:
            a.bot.set_my_commands.side_effect = rep_bot.TelegramError("offline menu failure")
        made.append(a)
        return a
    async def run(conn,**kwargs): return await real_run(conn,application_factory=factory,**kwargs)
    async def idle(): await asyncio.Event().wait()
    def workers(a,*,central):
        worker_events.append((a.bot.id,central,a.bot_data['scheduler']))
        return runtime_workers.start(a,[('local-only',idle)])
    async def tick(seconds):
        sleeps.append(seconds)
        if len(sleeps)==1:
            with database.get_db() as c: c.execute("UPDATE bot_registry SET status='disabled' WHERE bot_id=?",(BOT,))
        elif len(sleeps)==2:
            with database.get_db() as c: c.execute("UPDATE bot_registry SET status='active' WHERE bot_id=?",(BOT,))
        else: raise asyncio.CancelledError()
    monkeypatch.setattr(m,'run_registered_bots',run)
    monkeypatch.setattr(rep_bot,'BOT_TOKEN',str(BOT)+':synthetic')
    monkeypatch.setattr(rep_bot,'_start_application_workers',workers)
    monkeypatch.setattr(rep_bot.asyncio,'sleep',tick)
    with pytest.raises(asyncio.CancelledError): asyncio.run(rep_bot._run_multi_bot_runtime())
    assert sleeps==[5,5,5] and len(made)==2
    assert all(a.handlers and a.bot_data['enforce_v52_readiness'] for a in made)
    for app in made:
        app.bot.set_my_commands.assert_awaited_once()
        assert [event for event, _ in app.events].count("poll") == 1
    made[0].bot.set_chat_menu_button.assert_awaited_once()
    made[1].bot.set_chat_menu_button.assert_awaited_once()
    assert worker_events[0][:2]==worker_events[1][:2]==(BOT,True)
    assert worker_events[0][2] is worker_events[1][2]
    assert not m._ACTIVE
    assert all(runtime_workers.KEY not in a.bot_data for a in made)


def test_r200_primary_recovery_confirmation_observed_by_running_reconciler(monkeypatch):
    """One event loop: a live dedicated bot confirms recovery, next cycle starts primary."""
    import rep_bot, runtime_workers
    with database.get_db() as c:
        c.execute("UPDATE bot_registry SET status='pending',username='stored_primary' WHERE bot_id=?",(BOT,))
        c.execute("UPDATE bot_registry SET status='active',rep_id=202,token_cipher=? WHERE bot_id=?",
                  (encrypt_secret(str(OTHER_BOT)+':synthetic','hstagent/columns/v1'),OTHER_BOT))
    real_run=m.run_registered_bots
    states=[]; made=[]; cycles=[]; workers=[]
    def factory(token):
        a=App(token); a.add_error_handler=lambda h: None; made.append(a); return a
    async def reconcile(conn, **kwargs):
        result=await real_run(conn, application_factory=factory, **kwargs)
        states.append(tuple(result['started_bot_ids']))
        return result
    async def idle(): await asyncio.Event().wait()
    def start_workers(a, *, central):
        workers.append((a.bot.id,central,a.bot_data['scheduler']))
        return runtime_workers.start(a,[('fake-notice',idle)])
    async def press(callback):
        pages=[]
        async def edit(text,**kwargs): pages.append(SimpleNamespace(text=text,markup=kwargs['reply_markup']))
        async def answer(*args,**kwargs): pass
        update=SimpleNamespace(
            callback_query=SimpleNamespace(data=callback,edit_message_text=edit,answer=answer,message=None),
            effective_user=SimpleNamespace(id=ROOT),effective_chat=SimpleNamespace(id=ROOT,type='private'))
        context=SimpleNamespace(bot=SimpleNamespace(id=OTHER_BOT),user_data={},bot_data={})
        assert await rep_bot._dispatch_v52_callback(update,context,role='super_admin')
        return pages[-1]
    async def tick(seconds):
        cycles.append(seconds)
        if len(cycles)==1:
            assert states==[(OTHER_BOT,)]
            card=await press('v52:bot:view:'+str(BOT))
            preview=await press(_button(card,'v52:bot:pending:'))
            assert 'stored_primary' in preview.text
            yes=_button(preview,'v52:ok:')
            await press(yes); await press(yes)
        else:
            assert states[-1]==(BOT,OTHER_BOT)
            raise asyncio.CancelledError()
    monkeypatch.setattr(m,'run_registered_bots',reconcile)
    monkeypatch.setattr(rep_bot,'BOT_TOKEN',str(BOT)+':synthetic')
    monkeypatch.setattr(rep_bot,'_start_application_workers',start_workers)
    monkeypatch.setattr(rep_bot.asyncio,'sleep',tick)
    with pytest.raises(asyncio.CancelledError): asyncio.run(rep_bot._run_multi_bot_runtime())
    assert cycles==[5,5] and len(made)==2 and not m._ACTIVE
    assert [(bot,central) for bot,central,_ in workers]==[(OTHER_BOT,False),(BOT,True)]
    assert workers[0][2] is workers[1][2]
    assert _select('SELECT status,revision FROM bot_registry WHERE bot_id=?',(BOT,))[:]==('active',3)


def test_r200_original_pending_preview_rechecks_representative():
    """The initial registration nonce must also reject an owner disabled since preview."""
    from confirmation_service import create_confirmation
    pending()
    with database.get_db() as c:
        c.execute('BEGIN IMMEDIATE')
        confirmation=create_confirmation(c,actor_tg_id=ROOT,bot_id=BOT,action='bot.activate',
            target_type='bot_registry',target_id=9010,expected_revision=1,
            payload={'bot_id':9010,'rep_id':202,'is_primary':False,'username':'cached_identity','revision':1},now=100)
    with database.get_db() as c: c.execute('UPDATE representatives SET is_active=0 WHERE id=202')
    with database.get_db() as c:
        with pytest.raises(registry.BotRegistryError):
            registry.activate_bot(c,actor_tg_id=ROOT,bot_id=9010,source_bot_id=BOT,
                                  nonce=confirmation['nonce'],now=101)
    assert _select('SELECT status FROM bot_registry WHERE bot_id=9010')[0]=='pending'


def test_r200_recovery_unavailable_cipher_rolls_back_preview_version():
    pending()
    with database.get_db() as c: c.execute("UPDATE bot_registry SET token_cipher='invalid' WHERE bot_id=9010")
    with pytest.raises(registry.BotRegistryError): recover()
    assert _select('SELECT status,revision FROM bot_registry WHERE bot_id=9010')[:]==('pending',1)
    assert _select("SELECT COUNT(*) FROM action_confirmations WHERE target_id='9010'")[0]==0


@pytest.mark.parametrize('phase', ['requests','getMe','identity'])
def test_r026_real_ptb_partial_initialize_releases_transport(phase):
    """Use PTB's actual early-return shutdown behavior with wholly synthetic transports."""
    import json
    from telegram.ext import Application, ExtBot
    from telegram.request import BaseRequest
    requests=[]
    class Request(BaseRequest):
        def __init__(self, fail=False): self.open=False; self.fail=fail; requests.append(self)
        @property
        def read_timeout(self): return 1
        async def initialize(self):
            self.open=True
            if self.fail: raise RuntimeError('synthetic request initialize failure')
        async def shutdown(self): self.open=False
        async def do_request(self, url, method, **kwargs):
            if phase=='getMe': raise RuntimeError('synthetic getMe failure')
            assert url.endswith('/getMe'), 'no polling on identity mismatch'
            return 200,json.dumps({'ok':True,'result':{'id':8888,'is_bot':True,'first_name':'fake'}}).encode()
    def factory(token):
        bot=ExtBot(token=token,request=Request(fail=phase=='requests'),get_updates_request=Request())
        return Application.builder().bot(bot).build()
    async def exercise():
        with database.get_db() as c:
            args=runtime_args(factory)
            args['handler_factory']=lambda *a: []
            state=await m.run_registered_bots(c,**args)
        assert state['failed_bot_ids']==[BOT] and not state['applications']
        assert state['failures'][BOT]=={'requests':'RuntimeError','getMe':'NetworkError','identity':'MultiBotRuntimeError'}[phase]
        assert all(not r.open for r in requests)
        assert not m._ACTIVE
    asyncio.run(exercise())
