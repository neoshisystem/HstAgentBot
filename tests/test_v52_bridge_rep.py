import asyncio
from types import SimpleNamespace
import rep_panel
class Query:
    def __init__(self, data): self.data, self.edits = data, []
    async def answer(self, text=None, show_alert=False): pass
    async def edit_message_text(self, text, **kwargs): self.edits.append((text, kwargs))
def test_rep_without_bot_legacy_issue_closed_routes_to_shop(monkeypatch):
    monkeypatch.setattr(rep_panel.database, "get_pricing_plans",
        lambda **_k: [{"plan_code": "basic", "name": "Basic", "rep_price": 1000, "gb": 10, "days": 30}])
    q = Query("rep:new_acc_plans")
    user, chat = SimpleNamespace(id=700), SimpleNamespace(id=700, type="private")
    update = SimpleNamespace(callback_query=q, effective_user=user, effective_chat=chat,
        effective_message=SimpleNamespace(message_thread_id=None), message=SimpleNamespace())
    asyncio.run(rep_panel.handle_rep_callbacks(update, SimpleNamespace(user_data={}), {"id": 7, "name": "Rep", "scope_filter": "all"}))
    text, kwargs = q.edits[0]
    assert "مسیر قدیمی بسته" in text
    callbacks = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "v52:service" in callbacks
    assert not any(c.startswith("rep:new_plan_chosen:") for c in callbacks)


import time
import pytest
from unittest.mock import AsyncMock
from test_lab_activation import lab, db, ROOT, _event


def _rep_event(route, ready, monkeypatch):
    import database
    import rep_bot
    monkeypatch.setattr(database, "v52_feature_available", lambda *_: ready)
    with database.get_db() as conn:
        conn.execute("UPDATE user_settings SET active_persona='rep' WHERE user_id=?", (ROOT,))
    update, context = _event(route, actor=ROOT, bot_data={"enforce_v52_readiness": True})
    role, rep = rep_bot._persona_aware_role(update.effective_user, update.effective_chat, None)
    assert role == "rep" and rep
    return update, context, rep


@pytest.mark.parametrize("route", ["rep:new_acc_plans", "rep:new_acc_plans:all", "rep:new_plan_chosen:stale", "rep:issue_acc_direct:stale:noname"])
@pytest.mark.parametrize("direct", [False, True])
def test_rep_issuance_closed_before_intent_or_draft(lab, monkeypatch, route, direct):
    import database
    import rep_bot
    import v52_router
    update, context, rep = _rep_event(route, False, monkeypatch)
    def unexpected(*args, **kwargs):
        raise AssertionError("closed issuance must not access the catalogue or an intent")
    for name in ("create_rep_action_intent", "get_rep_action_intent", "begin_rep_action_intent", "get_plan", "get_pricing_plans"):
        monkeypatch.setattr(database, name, unexpected)
    context.user_data["rep_state"] = {"action":"keep"}
    ident = {"bot_id":context.bot.id,"actor_tg_id":ROOT,"chat_id":ROOT}
    draft = v52_router.DEFAULT_FSM.set(ident,"support_ticket_body",payload={"synthetic":"keep"},now=int(time.time()))
    try:
        if direct:
            asyncio.run(rep_panel.handle_rep_callbacks(update,context,rep))
        else:
            asyncio.run(rep_bot.handle_callback(update,context))
        assert "آمادگی امور مالی تأیید نشده" in str(update.callback_query.answer.call_args)
        assert not update.callback_query.edit_message_text.called
        assert context.user_data["rep_state"] == {"action":"keep"}
        assert v52_router.DEFAULT_FSM.peek(ident,now=int(time.time())) == draft
    finally:
        v52_router.DEFAULT_FSM.clear(ident)


@pytest.mark.parametrize("ready", [False, True])
def test_rep_stale_issuance_claim_gate(lab, monkeypatch, ready):
    import database
    import rep_bot
    update, context, rep = _rep_event("rep:issue_acc_direct:stale:noname", ready, monkeypatch)
    seen=[]
    monkeypatch.setattr(database,"get_rep_action_intent",lambda *a:{"action_type":"issue","status":"pending","expires_at":time.time()+100})
    monkeypatch.setattr(database,"begin_rep_action_intent",lambda *a:seen.append(a) or {"status":"not_found"})
    asyncio.run(rep_bot.handle_callback(update,context))
    assert seen == ([("stale",rep["id"],ROOT)] if ready else [])


def test_rep_issuance_text_preserves_closed_draft(lab, monkeypatch):
    import database
    update, context, rep = _rep_event("rep:new_plan_chosen:stale", False, monkeypatch)
    state={"action":"awaiting_new_acc_name","rep_id":rep["id"],"actor_tg_id":ROOT,"bot_id":context.bot.id,"ts":time.time(),"intent_id":"stale","return_callback":"rep:new_acc_plans"}
    context.user_data["rep_state"]=state.copy()
    update.message=SimpleNamespace(text="Synthetic",reply_text=AsyncMock())
    def unexpected(*a,**k): raise AssertionError("closed text must not access intent")
    monkeypatch.setattr(database,"get_rep_action_intent",unexpected)
    monkeypatch.setattr(database,"set_rep_action_intent_customer_name",unexpected)
    assert asyncio.run(rep_panel.process_rep_text_input(update,context,rep))
    assert "آمادگی امور مالی تأیید نشده" in str(update.message.reply_text.call_args)
    assert context.user_data["rep_state"]==state


def test_rep_issuance_nlp_closed_before_plan_or_intent(lab, monkeypatch):
    import database
    import rep_bot
    from test_xui_result_classification import FakeMessage
    update, context, rep = _rep_event("", False, monkeypatch)
    update.callback_query=None
    update.message=FakeMessage(text="Synthetic issue")
    update.effective_message=update.message
    monkeypatch.setattr(rep_bot.nlp_matcher,"detect_intent",lambda _: ("new_account",{"gb":20,"days":30,"comment":"Synthetic"}))
    def unexpected(*a,**k): raise AssertionError("closed NLP issue must not access plan or intent")
    monkeypatch.setattr(database,"get_plan",unexpected)
    monkeypatch.setattr(database,"create_rep_action_intent",unexpected)
    asyncio.run(rep_bot.handle_message(update,context))
    assert "آمادگی امور مالی تأیید نشده" in update.message.replies[-1][0]


@pytest.mark.parametrize("route", ["qrenew:SYN:synthetic", "qrenew_confirm:stale", "qrenew_execute:SYN:synthetic"])
def test_rep_quick_renewal_closed_before_panel_or_confirmation(lab, monkeypatch, route):
    import database
    import rep_bot
    update, context, _rep = _rep_event(route, False, monkeypatch)
    def unexpected(*a, **k):
        raise AssertionError("closed renewal may not access the panel or confirmation")
    for name in ("get_account_renewal_confirmation", "create_account_renewal_confirmation", "begin_rep_renewal_intent", "get_plan", "is_account_in_rep_scope"):
        monkeypatch.setattr(database, name, unexpected)
    monkeypatch.setattr(rep_bot.xui_manager, "inspect_client", unexpected)
    context.user_data["rep_state"] = {"action": "keep"}
    asyncio.run(rep_bot.handle_callback(update, context))
    assert "آمادگی امور مالی تأیید نشده" in str(update.callback_query.answer.call_args)
    assert context.user_data["rep_state"] == {"action":"keep"}
    assert not update.callback_query.edit_message_text.called


@pytest.mark.parametrize("ready,enforce", [(True, True), (False, False)])
def test_rep_quick_renewal_keeps_legacy_confirmation_checks_when_ready_or_unenforced(lab, monkeypatch, ready, enforce):
    import database
    import rep_bot
    update, context, _rep = _rep_event("qrenew_confirm:stale", ready, monkeypatch)
    context.bot_data["enforce_v52_readiness"] = enforce
    seen = []
    monkeypatch.setattr(database, "get_account_renewal_confirmation", lambda *a: seen.append(a) or None)
    asyncio.run(rep_bot.handle_callback(update, context))
    assert seen == [("stale", ROOT)]


def test_rep_renewal_nlp_closed_before_panel_or_intent(lab, monkeypatch):
    import database
    import rep_bot
    from test_xui_result_classification import FakeMessage
    update, context, _rep = _rep_event("", False, monkeypatch)
    update.callback_query = None
    update.message = FakeMessage(text="Synthetic renewal")
    update.effective_message = update.message
    monkeypatch.setattr(rep_bot.nlp_matcher, "detect_intent", lambda _: ("renew", {"gb":20,"days":30,"email":"synthetic@test.invalid"}))
    def unexpected(*a, **k):
        raise AssertionError("closed NLP renewal must not access the panel or intent")
    monkeypatch.setattr(rep_bot.xui_manager, "inspect_client", unexpected)
    monkeypatch.setattr(database, "get_plan", unexpected)
    monkeypatch.setattr(database, "begin_rep_renewal_intent", unexpected)
    asyncio.run(rep_bot.handle_message(update, context))
    assert "آمادگی امور مالی تأیید نشده" in update.message.replies[-1][0]
