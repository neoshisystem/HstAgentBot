import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
import payment_service
import rep_bot
class Message:
    def __init__(self):
        self.photo = [SimpleNamespace(file_id="photo-1")]
        self.message_thread_id = None
        self.media_group_id = None
        self.caption = None
        self.text = "not a V52 draft"
        self.replies = []
    async def reply_text(self, text, **kwargs): self.replies.append(text)
def test_receipt_route_and_nlp_exit(monkeypatch):
    monkeypatch.setattr(rep_bot.database, "get_user_role", lambda *a, **k: ("end_user", None))
    monkeypatch.setattr(rep_bot.database, "is_user_blocked", lambda _u: False)
    monkeypatch.setattr(rep_bot.database, "get_setting", lambda *a, **k: "0")
    monkeypatch.setattr(rep_bot.database, "get_db", lambda: nullcontext(object()))
    calls = []
    monkeypatch.setattr(payment_service, "submit_receipt", lambda conn, **kw: calls.append(kw) or {"receipt_id": 91, "replayed": True, "order_status": "pending_review"})
    async def no_op(*_a, **_k): return None
    monkeypatch.setattr(rep_bot, "process_receipt_notification_outbox", no_op)
    user, chat, msg = SimpleNamespace(id=900), SimpleNamespace(id=900, type="private"), Message()
    update = SimpleNamespace(message=msg, effective_user=user, effective_chat=chat)
    ctx = SimpleNamespace(user_data={"v52_payment_attempt_id": "11111111-1111-4111-8111-111111111111",
        "v52_payment_order_id": "ord-1", "v52_payment_amount": 2500, "v52_payment_pending": True},
        bot=SimpleNamespace(id=123))
    asyncio.run(rep_bot.handle_photo(update, ctx))
    assert calls and calls[0]["attempt_id"].startswith("11111111")
    assert "ثبت تکراری" in msg.replies[0]
    assert "v52_payment_attempt_id" not in ctx.user_data
    # No registered v5.2 text draft owns this message, so legacy NLP remains eligible.
    assert asyncio.run(rep_bot._route_v52_fsm_text(update, SimpleNamespace(
        user_data={}, bot=SimpleNamespace(id=123)
    ))) is False


from test_lab_activation import lab, db, ROOT, BOT, _event


def test_exit_shop_discards_draft(lab, monkeypatch):
    import asyncio
    import time
    import database
    import goods_ui
    import rep_bot
    import v52_router

    monkeypatch.setattr(database, "v52_feature_available", lambda *args: True)
    update, context = _event("v52:shop")
    ctx = rep_bot._v52_actor_context(update, context, "admin")
    goods_ui.begin_product_wizard(ctx)
    assert v52_router.DEFAULT_FSM.peek(ctx, now=int(time.time()))
    asyncio.run(rep_bot.handle_callback(update, context))
    assert v52_router.DEFAULT_FSM.peek(ctx, now=int(time.time())) is None
    assert update.callback_query.edit_message_text.called

import pytest

@pytest.mark.parametrize("smoke", [False, True])
@pytest.mark.parametrize("ready", [False, True])
def test_registration_percent_invalid_stays_in_admin_form(lab, monkeypatch, smoke, ready):
    import database, ui_v52
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    monkeypatch.setattr(database, "v52_feature_available", lambda feature=None: ready)
    key = "referral_purchase_reward_percent"
    u, c = _event("admin:prompt_setting:" + key, bot_data={"enforce_v52_readiness": True})
    q = u.callback_query
    m = u.effective_message
    m.date = datetime.now(timezone.utc)
    c.bot.edit_message_text = AsyncMock()
    m.reply_text = AsyncMock()
    m.delete = AsyncMock()
    u.message = None
    gate = rep_bot._SmokeAdmission("SyntheticOnly" * 2) if smoke else None
    if gate:
        gate.boundary -= 10
        u.callback_query, u.message = None, m
        m.text = gate.expected
        m.date = datetime.fromtimestamp(gate.boundary + 1, timezone.utc)
        asyncio.run(gate.check(u, c))
        u.callback_query, u.message = q, None
        m.date = datetime.now(timezone.utc)
        asyncio.run(gate.check(u, c))
    prompt = q.data
    q.data = "v52:persona:admin"
    asyncio.run(rep_bot.handle_callback(u, c))
    q.data = prompt
    asyncio.run(rep_bot.handle_callback(u, c))
    assert rep_bot._persona_aware_role(u.effective_user,u.effective_chat,None)[0] == "super_admin"
    state = ui_v52.wizard_state(c.user_data)
    assert state and state["return_callback"] == "admin:settings_cat:registration"
    before = database.get_setting(key)
    u.callback_query, u.message = None, m
    for value in ("not-a-number", "-1", "101", "1.2"):
        c.bot.edit_message_text.reset_mock()
        m.text = value
        if gate:
            asyncio.run(gate.check(u, c))
        asyncio.run(rep_bot.handle_message(u, c))
        assert not m.reply_text.called
        assert "عدد صحیح" in c.bot.edit_message_text.call_args.kwargs["text"]
        assert state["step"] == 0 and "value" not in state["values"]
    m.text = "۲۵"
    asyncio.run(rep_bot.handle_message(u, c))
    assert state["step"] == int(ready)
    if ready:
        assert state["values"]["value"] == "25"
    else:
        assert "آماده" in c.bot.edit_message_text.call_args.kwargs["text"]
    assert database.get_setting(key) == before
    u.callback_query, u.message = q, None
    q.data = "v52:wz:cancel"
    q.edit_message_text.reset_mock()
    asyncio.run(rep_bot.handle_callback(u, c))
    assert not ui_v52.wizard_state(c.user_data)
    assert "admin:prompt_setting:" + key in str(q.edit_message_text.call_args)
    assert database.get_setting(key) == before

