"""E002 acceptance through simulated Telegram and temporary SQLite."""
import asyncio
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import database
import payment_service
import receipt_review
import rep_bot
from test_callback_confirmations import BOT, OTHER_BOT, OWNER, ROOT, _select, db
from test_paid_renewal_worker import panel
from test_receipt_review_workflow import _confirm, _receipt
from test_user_callback_routing import make_update
from test_v52_receipts import _new_attempt


def _click(receipt_id, *, actor=ROOT, bot_id=BOT, callback="admin_approve_rcp_"):
    update, query, _ = make_update(f"{callback}{receipt_id}", user_id=actor)
    update.effective_chat.id = actor
    bot = SimpleNamespace(id=bot_id, send_message=AsyncMock())
    context = SimpleNamespace(bot=bot, bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, context))
    return query, context


def _upload_order(*, actor=OWNER, file_id="new-id", data=b"receipt bytes", bot_id=BOT, merchant="root",
                  get_file_error=None, **file_fields):
    _, attempt = _new_attempt(database, actor=actor, bot=bot_id, merchant=merchant, card_id=1,
                              now=int(time.time()))
    update, _, message = make_update(user_id=actor)
    update.effective_chat.id = actor
    message.photo = [SimpleNamespace(file_id=file_id, **file_fields)]
    message.media_group_id = None
    downloaded = SimpleNamespace(file_size=len(data), download_as_bytearray=AsyncMock(return_value=bytearray(data)))
    bot = SimpleNamespace(id=bot_id, get_file=AsyncMock(return_value=downloaded, side_effect=get_file_error))
    state = {"v52_payment_attempt_id": attempt["attempt_id"],
             "v52_payment_amount": 200, "v52_payment_pending": True}
    ctx = SimpleNamespace(bot=bot, bot_data={}, user_data=state)
    assert asyncio.run(rep_bot._submit_v52_order_receipt(update, ctx, "end_user"))
    return bot, _select("SELECT MAX(id) FROM payment_receipts")[0]


def test_order_submission_reads_bytes_using_issuing_bot(panel):
    bot, receipt_id = _upload_order()
    assert receipt_id is not None
    bot.get_file.assert_awaited_once_with("new-id")
    assert tuple(_select("SELECT receipt_id,source_bot_id,sha256 FROM receipt_file_fingerprints")) == (
        receipt_id, BOT, hashlib.sha256(b"receipt bytes").digest())


def test_same_telegram_file_id_does_not_decide_a_second_receipt(panel):
    first, _, _ = _receipt()
    _confirm(first)
    second, _, _ = _receipt(actor=102)
    receipt, _ = _confirm(second)
    assert receipt["status"] == "approved"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 2


def test_registered_admin_reaches_real_private_preview(panel):
    receipt_id, _, _ = _receipt()
    database.ensure_bot_user(982, role="admin")
    query, _ = _click(receipt_id, actor=982)
    assert query.edits
    assert _select("SELECT status FROM payment_receipts")[0] == "pending"


def _confirm_button(query):
    return query.edits[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data


def _press(data, *, actor=ROOT, bot_id=BOT):
    update, query, _ = make_update(data, user_id=actor)
    update.effective_chat.id = actor
    ctx = SimpleNamespace(bot=SimpleNamespace(id=bot_id, send_message=AsyncMock()), bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    return query


def test_equal_bytes_with_different_ids_warn_and_never_post_on_preview(panel):
    _, first = _upload_order(file_id="first-token")
    _, second = _upload_order(actor=102, file_id="second-token")
    query, _ = _click(second)
    first_code = database.get_payment_receipt(first)["tracking_code"]
    assert receipt_review.WARNING in query.edits[-1][0]
    assert first_code in query.edits[-1][0]
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    _confirm(first)
    confirmation = _confirm_button(query)
    assert _press(confirmation).answers[-1][0] == "تصمیم ثبت شد."
    _press(confirmation)
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 2
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='payment_receipt_order_reviewed'")[0] == 2


def test_v52_review_callback_uses_same_preview_and_masks_frozen_destination(panel):
    _, first = _upload_order(file_id="previous")
    _, target = _upload_order(actor=102, file_id="current")
    database.ensure_bot_user(982, role="admin")
    query = _press(f"v52:receipt:approve:{target}", actor=982)
    body = query.edits[-1][0]
    assert database.get_payment_receipt(first)["tracking_code"] in body
    assert _confirm_button(query).startswith("rreview:")
    assert "•••• 1111" in body
    assert "4111111111111111" not in body
    assert not _press(f"v52:receipt:approve:{target}", actor=OWNER).edits


def test_download_failure_still_submits_and_absence_is_not_payment_evidence(panel):
    _, first = _upload_order(get_file_error=TimeoutError("simulated Telegram failure"))
    assert database.get_payment_receipt(first)["status"] == "pending"
    assert _select("SELECT COUNT(*) FROM receipt_file_fingerprints")[0] == 0
    query, _ = _click(first)
    assert receipt_review.WARNING not in query.edits[-1][0]
    assert receipt_review.LIMITATION in query.edits[-1][0]


def _add_evidence(conn, *, bot, owner, code, fingerprint, status="approved"):
    from receipt_file_evidence import remember
    rid = conn.execute(
        "INSERT INTO payment_receipts(tracking_code,user_id,role,amount_toman,status) "
        "VALUES(?,102,'end_user',200,?)", (code, status),
    ).lastrowid
    remember(conn, receipt_id=rid, bot_id=bot, merchant_key=owner, fingerprint=fingerprint)
    return rid


def _rep_reviewer(conn):
    actor = 991
    conn.execute("INSERT INTO representatives(id,rep_code,name,telegram_id,scope_filter,is_active) "
                 "VALUES(991,'e002-synthetic','Fixture',?,'all',1)", (actor,))
    conn.execute("INSERT INTO bot_users(telegram_id,role,rep_id) VALUES(?,'rep',991)", (actor,))
    conn.execute("UPDATE bot_registry SET rep_id=991 WHERE bot_id=?", (OTHER_BOT,))
    conn.execute("UPDATE bank_cards SET merchant_key='rep:991' WHERE id=1")
    return actor


def test_real_private_roles_scope_before_limit_and_never_expose_foreign_owner(panel):
    with database.get_db() as conn:
        rep = _rep_reviewer(conn)
    _, target = _upload_order(bot_id=OTHER_BOT, merchant="rep:991")
    database.ensure_bot_user(982, role="admin")
    database.ensure_bot_user(983, role="super_admin")
    fingerprint = hashlib.sha256(b"receipt bytes").digest()
    with database.get_db() as conn:
        for n in range(7):
            _add_evidence(conn, bot=OTHER_BOT, owner="rep:991", code=f"OWN-{n}", fingerprint=fingerprint)
        for n in range(7):
            _add_evidence(conn, bot=OTHER_BOT, owner="root", code=f"FOREIGN-MERCHANT-{n}", fingerprint=fingerprint)
        _add_evidence(conn, bot=BOT, owner="rep:991", code="FOREIGN-BOT", fingerprint=fingerprint)
    for actor in (982, 983, rep):
        query, _ = _click(target, actor=actor, bot_id=OTHER_BOT)
        body = query.edits[-1][0]
        assert receipt_review.WARNING in body
        assert all(f"OWN-{i}" in body for i in range(2, 7))
        assert "OWN-0" not in body and "OWN-1" not in body and "FOREIGN" not in body
        assert sum(line.startswith("• ") for line in body.splitlines()) == 5
    root, _ = _click(target, bot_id=OTHER_BOT)
    assert "FOREIGN-MERCHANT-6" in root.edits[-1][0] and "FOREIGN-BOT" in root.edits[-1][0]
    for actor, bot in ((OWNER, OTHER_BOT), (982, BOT), (ROOT, BOT)):
        denied, _ = _click(target, actor=actor, bot_id=bot)
        assert denied.edits == [] and denied.answers[-1][1]


def test_foreign_only_evidence_is_indistinguishable_from_no_evidence(panel):
    _, target = _upload_order()
    database.ensure_bot_user(982, role="admin")
    before, _ = _click(target, actor=982)
    with database.get_db() as conn:
        fingerprint = hashlib.sha256(b"receipt bytes").digest()
        _add_evidence(conn, bot=BOT, owner="rep:991", code="HIDDEN", fingerprint=fingerprint, status="rejected")
        _add_evidence(conn, bot=OTHER_BOT, owner="root", code="OTHER-BOT", fingerprint=fingerprint)
    after, _ = _click(target, actor=982)
    assert after.edits[-1][0] == before.edits[-1][0]
    assert after.answers == before.answers
    assert receipt_review.WARNING not in after.edits[-1][0]


@pytest.mark.parametrize("role", ["admin", "super_admin", "rep"])
def test_revoked_reviewer_cannot_use_existing_confirmation(panel, role):
    actor, bot, merchant = 982, BOT, "root"
    if role == "rep":
        with database.get_db() as conn:
            actor = _rep_reviewer(conn)
        bot, merchant = OTHER_BOT, "rep:991"
    else:
        database.ensure_bot_user(actor, role=role)
    _, target = _upload_order(bot_id=bot, merchant=merchant)
    query, _ = _click(target, actor=actor, bot_id=bot)
    nonce = _confirm_button(query)
    with database.get_db() as conn:
        if role == "rep":
            conn.execute("UPDATE representatives SET is_active=0 WHERE telegram_id=?", (actor,))
        else:
            conn.execute("UPDATE bot_users SET role='end_user' WHERE telegram_id=?", (actor,))
    denied = _press(nonce, actor=actor, bot_id=bot)
    assert not denied.edits and denied.answers[-1][1]
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _select("SELECT consumed_at FROM action_confirmations")[0] is None
    assert database.get_payment_receipt(target)["status"] == "pending"


def test_finance_topic_alert_keeps_all_detail_in_actors_private_chat(panel, monkeypatch):
    _, first = _upload_order(file_id="a")
    _, target = _upload_order(actor=102, file_id="b")
    group, thread = -100901, 77
    monkeypatch.setattr("forum_manager.resolve_topic_destination", lambda *a, **kw: (group, thread))
    update, query, _ = make_update(f"admin_approve_rcp_{target}", user_id=ROOT, chat_type="supergroup")
    update.effective_chat.id = group
    update.effective_message.message_thread_id = thread
    bot = SimpleNamespace(id=BOT, send_message=AsyncMock())
    ctx = SimpleNamespace(bot=bot, bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert not query.edits and query.answers == [(receipt_review.WARNING, True)]
    sent = bot.send_message.await_args.kwargs
    assert sent["chat_id"] == ROOT and "message_thread_id" not in sent
    assert database.get_payment_receipt(first)["tracking_code"] in sent["text"]
    callback = sent["reply_markup"].inline_keyboard[0][0].callback_data
    query.data = callback
    asyncio.run(rep_bot.handle_callback(update, ctx))
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    assert _press(callback).answers[-1][0] == "تصمیم ثبت شد."


@pytest.mark.parametrize("size,stage,accepted", [
    (20 * 1024 * 1024, "actual", True),
    (20 * 1024 * 1024 + 1, "photo", False),
    (20 * 1024 * 1024 + 1, "metadata", False),
    (20 * 1024 * 1024 + 1, "actual", False),
])
def test_20_mib_limit_checks_metadata_and_actual_bytes(size, stage, accepted):
    from receipt_file_evidence import fingerprint_photo
    data = bytearray(size if stage == "actual" else 5)
    photo = SimpleNamespace(file_id="opaque", file_size=size if stage == "photo" else None)
    remote = SimpleNamespace(file_size=size if stage == "metadata" else None,
                             download_as_bytearray=AsyncMock(return_value=data))
    bot = SimpleNamespace(get_file=AsyncMock(return_value=remote))
    result = asyncio.run(fingerprint_photo(bot, photo))
    assert result == (hashlib.sha256(data).digest() if accepted else None)
    assert bot.get_file.await_count == (0 if stage == "photo" else 1)
    assert remote.download_as_bytearray.await_count == (1 if stage == "actual" else 0)


def test_one_timeout_covers_file_lookup_and_payload_and_times_out_without_losing_order(panel, monkeypatch):
    import receipt_file_evidence as evidence
    assert evidence.RECEIPT_FILE_DOWNLOAD_TIMEOUT_SECONDS == 8
    monkeypatch.setattr(evidence, "RECEIPT_FILE_DOWNLOAD_TIMEOUT_SECONDS", 0.05)
    stages = []

    async def delayed_download():
        stages.append("payload")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            stages.append("cancelled")
            raise

    async def delayed_lookup(_):
        stages.append("lookup")
        await asyncio.sleep(0.02)
        return SimpleNamespace(file_size=1, download_as_bytearray=delayed_download)

    _, receipt = _upload_order(get_file_error=delayed_lookup)
    assert stages == ["lookup", "payload", "cancelled"]
    assert database.get_payment_receipt(receipt)["status"] == "pending"
    assert _select("SELECT COUNT(*) FROM receipt_file_fingerprints")[0] == 0


@pytest.fixture
def pre_order_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "legacy.sqlite3")
    for module in (config, database, rep_bot):
        monkeypatch.setattr(module, "ADMIN_TELEGRAM_ID", ROOT)
    database.init_db()
    return tmp_path


def _upload_legacy(actor=OWNER, *, file_id="legacy-id", receipt_code=None):
    database.ensure_bot_user(actor)
    update, _, message = make_update(user_id=actor)
    update.effective_chat.id = actor
    message.photo = [SimpleNamespace(file_id=file_id)]
    remote = SimpleNamespace(file_size=None, download_as_bytearray=AsyncMock(return_value=bytearray(b"receipt bytes")))
    bot = SimpleNamespace(id=BOT, get_file=AsyncMock(return_value=remote))
    ctx = SimpleNamespace(bot=bot, bot_data={"legacy_only": True},
                          user_data={"deposit_amount": 200, "deposit_role": "end_user", "active_receipt_code": receipt_code})
    asyncio.run(rep_bot.handle_photo(update, ctx))
    return bot, _select("SELECT MAX(id) FROM payment_receipts")[0]


def test_legacy_requires_bank_review_before_approval(pre_order_db):
    receipt = database.submit_payment_receipt(OWNER, "end_user", 200, "legacy-fake", source_bot_id=BOT)
    query, _ = _click(receipt["id"])
    assert database.get_payment_receipt(receipt["id"])["status"] == "pending"
    assert "حساب مقصد" in query.edits[-1][0]


def test_legacy_without_recorded_source_does_not_guess_bot_or_match(pre_order_db):
    code = database.create_payment_receipt(OWNER, "end_user", 200, photo_id="unbound-photo")
    query, _ = _click(code)
    assert not query.edits and query.answers[-1][1]
    assert database.get_payment_receipt(code)["status"] == "pending"
    assert _select("SELECT COUNT(*) FROM receipt_file_fingerprints")[0] == 0


def test_legacy_storage_upgrade_delivery_and_exact_once(pre_order_db):
    old_code = database.create_payment_receipt(OWNER, "end_user", 200)
    with database.get_db() as conn:
        conn.execute("DROP TABLE legacy_receipt_confirmations")
        conn.execute("DROP TABLE receipt_file_fingerprints")
        original = tuple(conn.execute("SELECT * FROM payment_receipts").fetchone())
    database.init_db()
    database.init_db()
    assert tuple(_select("SELECT * FROM payment_receipts")) == original
    assert _select("SELECT 1 FROM sqlite_master WHERE name='payment_orders'") is None
    _, first = _upload_legacy(receipt_code=old_code)
    bot, target = _upload_legacy(102, file_id="legacy-other-token")
    bot.get_file.assert_awaited_once_with("legacy-other-token")
    assert _select("SELECT sha256 FROM receipt_file_fingerprints WHERE receipt_id=?", (target,))[0] == hashlib.sha256(
        b"receipt bytes").digest()
    code = database.get_payment_receipt(first)["tracking_code"]
    query, _ = _click(target)
    assert receipt_review.WARNING in query.edits[-1][0] and code in query.edits[-1][0]
    denied, _ = _click(target, bot_id=OTHER_BOT)
    assert not denied.edits and denied.answers[-1][1]
    nonce = _confirm_button(query)
    assert _press(nonce).answers[-1][0] == "تصمیم ثبت شد."
    _press(nonce)
    assert database.get_user_wallet_balance(102) == 200
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='payment_receipt_approved'")[0] == 1


def test_legacy_rejection_reason_requires_confirmation_and_is_audited(pre_order_db):
    _, target = _upload_legacy()
    update, query, message = make_update(f"admin_reject_rcp_{target}", user_id=ROOT)
    update.effective_chat.id = ROOT
    bot = SimpleNamespace(id=BOT, send_message=AsyncMock())
    ctx = SimpleNamespace(bot=bot, bot_data={}, user_data={})
    asyncio.run(rep_bot.handle_callback(update, ctx))
    message.text = "حساب مقصد بستانکار نشده است."
    asyncio.run(rep_bot.handle_message(update, ctx))
    assert database.get_payment_receipt(target)["status"] == "pending"
    callback = message.replies[-1][1]["reply_markup"].inline_keyboard[0][0].callback_data
    assert _press(callback).answers[-1][0] == "تصمیم ثبت شد."
    assert database.get_payment_receipt(target)["rejection_reason"] == message.text
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action='payment_receipt_rejected'")[0] == 1
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0


@pytest.mark.parametrize("path", ["order", "legacy"])
def test_parallel_decisions_post_once_with_matching_file(request, path):
    if path == "order":
        request.getfixturevalue("panel")
        _upload_order()
        _, target = _upload_order(actor=102)
    else:
        request.getfixturevalue("pre_order_db")
        _upload_legacy()
        _, target = _upload_legacy(102)
    queries = [_click(target)[0] for _ in range(2)]
    nonces = [_confirm_button(q) for q in queries]
    assert all(receipt_review.WARNING in q.edits[-1][0] for q in queries)
    barrier = Barrier(2)

    def decide(callback):
        barrier.wait(timeout=5)
        return _press(callback).answers[-1][0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, nonces))
    assert results.count("تصمیم ثبت شد.") == 1
    assert _select("SELECT status FROM payment_receipts WHERE id=?", (target,))[0] == "approved"
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1
    assert _select("SELECT COUNT(*) FROM audit_logs WHERE action IN "
                   "('payment_receipt_approved','payment_receipt_order_reviewed')")[0] == 1


@pytest.mark.parametrize("path,table", [("order", "action_confirmations"), ("legacy", "legacy_receipt_confirmations")])
def test_audit_failure_rolls_back_credit_confirmation_and_status(request, path, table):
    if path == "order":
        request.getfixturevalue("panel")
        _, target = _upload_order()
    else:
        request.getfixturevalue("pre_order_db")
        _, target = _upload_legacy()
    query, _ = _click(target)
    callback = _confirm_button(query)
    nonce = callback.split(":", 1)[1]
    with database.get_db() as conn:
        conn.execute("CREATE TRIGGER fail_e002_audit BEFORE INSERT ON audit_logs "
                     "BEGIN SELECT RAISE(ABORT,'fixture audit failure'); END")
    assert _press(callback).answers[-1][1]
    assert database.get_payment_receipt(target)["status"] == "pending"
    assert _select(f"SELECT consumed_at FROM {table} WHERE nonce=?", (nonce,))[0] is None
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 0
    with database.get_db() as conn:
        conn.execute("DROP TRIGGER fail_e002_audit")
    assert _press(callback).answers[-1][0] == "تصمیم ثبت شد."
    assert _select("SELECT COUNT(*) FROM financial_ledger")[0] == 1
