"""One-use Root adjustments with a durable panel target and local-only finalization retry."""
from __future__ import annotations

import asyncio
from datetime import datetime
from fractions import Fraction
import json
import hashlib
import re
import time
import uuid
from zoneinfo import ZoneInfo

import config
from panel_effects import mutation_receipt, node_application_unverified
import database
from confirmation_service import consume_confirmation, create_confirmation
from crypto_store import encrypt_secret
from operation_service import _atomic, account_operation_busy
from operation_worker import claim_prepared, dispatch_claimed
from panel_effects import account_binding, account_projection, client_effect, exact_effect
from reservation_service import PERSISTENT_LOCK_EXPIRY
from runtime_workers import run_in_thread
from ui_v52 import button, render_page
from v52_models import MutationResult

ACTION = "account.adjust"
KIND = "root_account_adjustment"
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
DOMAIN = "hstagent/columns/v1"


CONNECTION = {"pause": "قطع موقت", "resume": "وصل مجدد", "suspend": "تعلیق مدیریتی", "lift": "رفع تعلیق"}


def connection_modes(conn, ctx, aid, excluding=None):
    from access_service import connection_block, _is_direct_seller
    from authorization_policy import current
    from identity_service import active_rep_membership
    from registration_service import registration_tenant
    actor, bot = ctx.get("actor_tg_id"), ctx.get("bot_id")
    if (ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor
            or type(actor) is not int or type(bot) is not int or min(actor, bot) <= 0):
        return ()
    current(conn, actor, bot_id=bot)
    account = _account(conn, aid)
    tenant = registration_tenant(conn, bot)
    if tenant is not None and account["rep_id"] != tenant and account["seller_key"] != f"rep:{tenant}":
        return ()
    root = actor == int(config.ADMIN_TELEGRAM_ID)
    member = active_rep_membership(conn, actor) if ctx.get("persona") == "rep" else None
    manager = root or bool(member and member["rep_id"] == account["rep_id"]
                           and tenant in (None, account["rep_id"])
                           and _is_direct_seller(conn, account, actor) and account["owner_tg_id"] != actor)
    if not manager and account["owner_tg_id"] != actor:
        return ()
    block = connection_block(conn, aid, excluding=excluding)
    if block:
        mode, issuer, origin = block
        if manager and mode == "pause" and issuer == account["owner_tg_id"] and actor != issuer:
            return ("suspend",)
        if not root and (issuer != actor or origin != bot):
            return ()
        if mode == "suspend" and manager:
            return ("lift",)
        return ("resume",) if mode == "pause" else ()
    return ("pause", "suspend") if manager else ("pause",)


def _authority(conn, ctx, aid, mode, excluding=None):
    if mode in CONNECTION:
        if mode not in connection_modes(conn, ctx, aid, excluding):
            raise PermissionError("مجوز تغییر اتصال یا منشأ توقف معتبر نیست.")
        return ctx["actor_tg_id"], ctx["bot_id"]
    from access_service import connection_block
    if connection_block(conn, aid, excluding=excluding):
        raise PermissionError("ابتدا وضعیت توقف سرویس را بررسی کنید.")
    return _root(conn, ctx)


def _scope_digest(client, inbound_ids):
    if not client.credential_revision or not inbound_ids:
        return None
    return hashlib.sha256(json.dumps([client.ref, client.credential_revision,
                                      client.subscription_id, inbound_ids]).encode()).hexdigest()


def _eligible(before, enable, now):
    return (before.get("enabled") is (not enable)
            and type(before.get("used_bytes")) is int and before["used_bytes"] >= 0
            and (not enable or (
                (before.get("time_mode") == "unlimited" or
                 (before.get("time_mode") == "dated" and before["expires_at"] > now))
                and (before.get("quota_mode") == "unlimited" or
                     (before.get("quota_mode") == "finite" and before["used_bytes"] < before["quota_bytes"])))))


def _root(conn, ctx):
    actor = ctx.get("actor_tg_id")
    bot = ctx.get("bot_id")
    if (type(actor) is not int or actor <= 0 or actor != int(config.ADMIN_TELEGRAM_ID)
            or ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor
            or type(bot) is not int or bot <= 0):
        raise PermissionError("این عملیات فقط در گفت‌وگوی خصوصی مدیر کل مجاز است.")
    user = conn.execute("SELECT is_blocked FROM bot_users WHERE telegram_id=?", (actor,)).fetchone()
    current_bot = conn.execute("SELECT status FROM bot_registry WHERE bot_id=?", (bot,)).fetchone()
    if (user is not None and user[0]) or current_bot is None or current_bot[0] != "active":
        raise PermissionError("مجوز جاری مدیر یا بات معتبر نیست.")
    return actor, bot


def _account(conn, account_id):
    row = conn.execute(
        "SELECT a.*,p.lifecycle FROM accounts a JOIN panels p ON p.id=a.panel_id "
        "WHERE a.id=? AND a.deleted_at IS NULL", (account_id,),
    ).fetchone()
    if row is None or row["lifecycle"] != "active":
        raise ValueError("حساب باید به یک پنل فعال متصل باشد.")
    return row


def _target(mode, text, now):
    value = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789."))
    if mode == "set_quota_bytes":
        match = re.fullmatch(r"([0-9]{1,19}(?:\.[0-9]{1,12})?)\s+(B|KiB|MiB|GiB)", value)
        if match:
            amount = Fraction(match[1]) * UNITS[match[2]]
            if amount.denominator == 1 and 0 < amount < 2**63:
                return {"quota_mode": "finite", "quota_bytes": int(amount)}
        raise ValueError("حجم مثبت را با واحد B، KiB، MiB یا GiB وارد کنید.")
    if mode == "unlimited_quota":
        return {"quota_mode": "unlimited", "quota_bytes": None}
    if mode == "unlimited_time":
        return {"time_mode": "unlimited", "expires_at": None}
    if mode == "reset_usage":
        return {"used_bytes": 0}
    if mode == "set_remaining_days" and re.fullmatch(r"[0-9]{1,6}", value) and int(value) > 0:
        expires = now + int(value) * 86400
    elif mode == "set_expiry_utc" and re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?", value):
        expires = int(datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Tehran")).timestamp())
    else:
        raise ValueError("تاریخ تهران یا تعداد روز صحیح و مثبت را وارد کنید.")
    if not now < expires <= PERSISTENT_LOCK_EXPIRY:
        raise ValueError("زمان انقضا باید در آینده و در محدودهٔ معتبر باشد.")
    return {"time_mode": "dated", "expires_at": expires}


PROMPTS = {
    "suspend": "دلیل کوتاه تعلیق را بدون اطلاعات محرمانه بنویسید.",
    "lift": "دلیل کوتاه رفع تعلیق را بدون اطلاعات محرمانه بنویسید.",
    "set_quota_bytes": "حجم و واحد B، KiB، MiB یا GiB را وارد کنید.",
    "set_remaining_days": "تعداد روز باقی‌مانده را به عدد صحیح مثبت وارد کنید.",
    "set_expiry_utc": "زمان تهران را با قالب YYYY-MM-DD HH:MM وارد کنید.",
}


def begin(ctx, account_id, mode, *, now):
    from v52_router import DEFAULT_FSM
    with database.get_db() as conn:
        _authority(conn, ctx, account_id, mode)
        _account(conn, account_id)
    DEFAULT_FSM.set(ctx, "root_adjustment", payload={"account_id": account_id, "mode": mode},
                    parent_callback=f"v52:account:{account_id}", now=now)
    return render_page("تنظیم حساب", PROMPTS[mode], persona=ctx.get("persona") or "admin", page_kind="form",
                       parent_callback=f"v52:account:{account_id}")


def _display(effect):
    quota = "نامحدود" if effect["quota_mode"] == "unlimited" else f"{effect['quota_bytes']} بایت"
    expires = effect.get("expires_at")
    if effect["time_mode"] == "unlimited":
        expiry = "نامحدود"
    elif effect["time_mode"] == "on_hold":
        expiry = "شروع پس از اتصال"
    else:
        expiry = datetime.fromtimestamp(expires, ZoneInfo("Asia/Tehran")).isoformat(sep=" ", timespec="seconds")
    usage = effect.get("used_bytes", "نامعلوم")
    enabled = "فعال" if effect["enabled"] else "غیرفعال"
    return f"حجم: {quota} | انقضا: {expiry} | مصرف: {usage} | وضعیت: {enabled}"


async def preview(ctx, account_id, mode, text="", *, now):
    connection = mode in CONNECTION
    reason = " ".join(text.split()) if mode in ("suspend", "lift") else ""
    if mode in ("suspend", "lift") and not 3 <= len(reason) <= 160:
        raise ValueError("دلیل باید بین ۳ و ۱۶۰ نویسه باشد.")
    change = {"enabled": mode in ("resume", "lift")} if connection else _target(mode, text, now)
    with database.get_db() as conn:
        _authority(conn, ctx, account_id, mode)
        account = _account(conn, account_id)
        underlying = None
        if mode in ("suspend", "lift"):
            from access_service import connection_block
            block = connection_block(conn, account_id)
            if block and block[0] == "pause":
                underlying = block
            elif mode == "lift":
                last = conn.execute(
                    "SELECT expected_effect_json FROM panel_operations WHERE account_id=? "
                    "AND kind=? AND state='succeeded' ORDER BY rowid DESC LIMIT 1", (account_id, KIND)
                ).fetchone()
                underlying = json.loads(last[0])["snapshot"].get("underlying_pause")
            if underlying:
                change["enabled"] = False
        panel_id, email = account["panel_id"], account["email"]
        version = account_binding(conn, account_id, panel_id)
    adapter = database.get_panel_adapter_for_account(account_id)
    if connection:
        from panel_adapters.xui_openapi import XUIOpenAPIAdapter
        if not isinstance(adapter, XUIOpenAPIAdapter) or not adapter.capabilities.supports("set_client_enabled"):
            raise ValueError("تغییر اتصال در این پنل پشتیبانی نمی‌شود.")
    lookup = await adapter.get_client(email)
    before = client_effect(lookup.client, account_id=account_id, panel_id=panel_id, identifier=email) if lookup.state == "found" else None
    if before is None or not {"quota_mode", "time_mode", "enabled"} <= before.keys():
        raise ValueError("وضعیت فعلی حساب از پنل تأیید نشد.")
    keys = {"quota_mode", "quota_bytes", "time_mode", "expires_at", "on_hold_expiry_ms", "used_bytes", "enabled"}
    before = {key: value for key, value in before.items() if key in keys}
    scope_digest = None
    if connection:
        scope_digest = _scope_digest(lookup.client, lookup.evidence.get("inbound_ids"))
        if not scope_digest:
            raise ValueError("هویت پنل یا مسیرهای سرویس تأیید نشد.")
    if connection and (not _eligible(before, change["enabled"], now) if not underlying
                       else before["enabled"] is not False or "used_bytes" not in before):
        raise ValueError("وضعیت اتصال، اعتبار یا مصرف برای این تغییر مجاز نیست.")
    target = {**before, **change}
    if connection:
        target.pop("used_bytes", None)  # traffic may advance while confirmation is open
    if target["time_mode"] != "on_hold":
        target.pop("on_hold_expiry_ms", None)
    may_reenable = (mode == "reset_usage" and before["quota_mode"] == "finite"
                    and not before["enabled"] and before.get("used_bytes") is not None
                    and before["used_bytes"] >= before["quota_bytes"])
    if may_reenable:
        target.pop("enabled")
    with database.get_db() as conn, _atomic(conn):
        actor, bot = _authority(conn, ctx, account_id, mode)
        account = _account(conn, account_id)
        if account_binding(conn, account_id, panel_id) != version:
            raise ValueError("اتصال حساب یا پنل تغییر کرد. پیش‌نمایش را دوباره بسازید.")
        confirm = create_confirmation(
            conn, actor_tg_id=actor, bot_id=bot, action=ACTION, target_type="account",
            target_id=account_id, expected_revision=account["revision"], now=now,
            payload={"panel_id": panel_id, "version": version, "chat_id": actor,
                     "mode": mode, "target": target, "reason": reason,
                     "before": before if connection else {}, "scope_digest": scope_digest, "underlying_pause": underlying},
        )
    after = _display({**before, **target})
    if may_reenable:
        after += "\nبازنشانی مصرف ممکن است حسابی را که به سقف حجم رسیده دوباره فعال کند."
    if connection:
        from account_card_service import _format_bytes
        detail = (f"{CONNECTION[mode]} · {account['account_code']}\n"
                  f"مصرف: {_format_bytes(before['used_bytes'])} · زمان و حجم تغییر نمی‌کند."
                  + ("\nتوقف مالک حفظ می‌شود." if underlying else "")
                  + ("\nدلیل: " + reason if reason else "")
                  + "\nتغییر وضعیت پنل، پایان همهٔ نشست‌ها را تضمین نمی‌کند.")
        return render_page("تأیید تغییر اتصال", detail, persona=ctx.get("persona") or "user",
                           page_kind="preview", parent_callback=f"v52:account:{account_id}",
                           rows=[[button("تأیید", confirm["callback_ok"]), button("لغو", confirm["callback_no"])]])
    return render_page("پیش‌نمایش تنظیم حساب",
                       f"حساب {account_id}، پنل {panel_id}\nپیش از تغییر: {_display(before)}\nپس از تغییر: {after}",
                       persona=ctx.get("persona") or "admin", page_kind="preview", parent_callback=f"v52:account:{account_id}",
                       rows=[[button("تأیید", confirm["callback_ok"]), button("لغو", confirm["callback_no"])]])


def _prepare(ctx, nonce, now):
    with database.get_db() as conn, _atomic(conn):
        actor, bot = ctx.get("actor_tg_id"), ctx.get("bot_id")
        confirmation = conn.execute("SELECT * FROM action_confirmations WHERE nonce=?", (nonce,)).fetchone()
        if (confirmation is None or confirmation["action"] != ACTION or confirmation["target_type"] != "account"
                or confirmation["actor_tg_id"] != actor or confirmation["bot_id"] != bot):
            raise PermissionError("این تأیید به مدیر یا بات جاری تعلق ندارد.")
        aid = int(confirmation["target_id"])
        data = json.loads(confirmation["payload_json"])
        _authority(conn, ctx, aid, data["mode"], confirmation["operation_id"])
        if data["chat_id"] != ctx["chat_id"]:
            raise PermissionError("گفت‌وگو با پیش‌نمایش منطبق نیست.")
        if confirmation["consumed_at"] is not None:
            prior = conn.execute(
                "SELECT operation_id FROM panel_operations WHERE operation_id=? AND idempotency_key=? "
                "AND kind=? AND actor_tg_id=? AND bot_id=? AND account_id=? AND panel_id=?",
                (confirmation["operation_id"], f"root-adjustment:{nonce}", KIND, actor, bot, aid, data["panel_id"]),
            ).fetchone()
            if prior is None:
                raise ValueError("این تأیید به عملیات معتبر متصل نیست.")
            return prior[0]
        account = _account(conn, aid)
        if (account["panel_id"] != data["panel_id"]
                or account_binding(conn, aid, data["panel_id"]) != data["version"]):
            raise ValueError("حساب یا پنل پس از پیش‌نمایش تغییر کرده است.")
        key = f"account:{aid}"
        if account_operation_busy(conn, aid, account["account_code"], now):
            raise ValueError("حساب برای عملیات دیگری قفل است.")
        operation_id, lock_token = str(uuid.uuid4()), uuid.uuid4().hex
        consume_confirmation(conn, nonce=nonce, actor_tg_id=actor, bot_id=bot, action=ACTION,
                             target_type="account", target_id=aid, expected_revision=account["revision"],
                             now=now, operation_id=operation_id)
        conn.execute("DELETE FROM operation_locks WHERE lock_key=? AND expires_at<=?", (key, now))
        conn.execute("INSERT INTO operation_locks(lock_key,token,expires_at) VALUES(?,?,?)",
                     (key, lock_token, PERSISTENT_LOCK_EXPIRY))
        payload = {"account_id": aid, "panel_id": account["panel_id"], "email": account["email"], **data}
        conn.execute(
            "INSERT INTO panel_operations(operation_id,actor_tg_id,bot_id,account_id,panel_id,kind,"
            "request_cipher,expected_effect_json,state,lock_key,lock_token,idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,'prepared',?,?,?,?,?)",
            (operation_id, actor, bot, aid, account["panel_id"], KIND,
             encrypt_secret(json.dumps(payload, sort_keys=True), DOMAIN),
             json.dumps({"snapshot": {"version": data["version"],
                         "underlying_pause": data.get("underlying_pause"),
                         "connection": data["mode"] if data["mode"] in CONNECTION else None}, "target": data["target"]}, sort_keys=True),
             key, lock_token, f"root-adjustment:{nonce}", now, now),
        )
        return operation_id


def _owns(conn, row, now):
    return conn.execute("SELECT 1 FROM operation_locks WHERE lock_key=? AND token=? AND expires_at>?",
                        (row["lock_key"], row["lock_token"], now)).fetchone() is not None


def _finish(conn, operation_id, now):
    with _atomic(conn):
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
        if row["state"] != "dispatching" or row["lease_until"] is not None:
            return row["state"]
        expected = json.loads(row["expected_effect_json"])
        evidence = json.loads(row["evidence_json"] or "{}")
        outcome = evidence.get("outcome")
        account = conn.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
        if (not _owns(conn, row, now) or evidence.get("generation") != row["generation"]
                or account_binding(conn, row["account_id"], row["panel_id"]) != expected["snapshot"]["version"]):
            return "needs_reconciliation"
        if outcome == "success":
            observed = evidence.get("expected_effect")
            if exact_effect(expected["target"], observed) is None:
                return "needs_reconciliation"
            mapping = ({"enable": observed["enabled"]} if expected["snapshot"].get("connection")
                       else account_projection(observed))
            assignments = ",".join(f"{column}=?" for column in mapping)
            conn.execute(f"UPDATE accounts SET {assignments},revision=revision+1 WHERE id=?",
                         (*mapping.values(), row["account_id"]))
            state = "succeeded"
        elif outcome == "definite_failure" and evidence.get("not_applied_proven") is True:
            state = "definite_failure"
        else:
            return "needs_reconciliation"
        database._insert_audit(conn.cursor(), account["rep_id"], account["account_code"], account["email"],
                               KIND, row["actor_tg_id"], "Root" if row["actor_tg_id"] == int(config.ADMIN_TELEGRAM_ID) else "Actor",
                               {"operation_id": operation_id, "outcome": outcome, "target": expected["target"], "mode": expected["snapshot"].get("connection")},
                               "success" if state == "succeeded" else "failed")
        conn.execute("UPDATE panel_operations SET state=?,updated_at=? WHERE operation_id=?", (state, now, operation_id))
        conn.execute("DELETE FROM operation_locks WHERE lock_key=? AND token=?", (row["lock_key"], row["lock_token"]))
        return state


async def _panel_change(ctx, operation_id, generation, payload, expected, clock):
    def before_write():
        with database.get_db() as conn, _atomic(conn):
            try:
                _authority(conn, ctx, payload["account_id"], payload["mode"], operation_id)
            except (PermissionError, ValueError):
                return False
            row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?", (operation_id,)).fetchone()
            now = int(clock())
            return (row is not None and row["state"] == "dispatching" and row["generation"] == generation
                    and row["lease_until"] is not None and row["lease_until"] > now and _owns(conn, row, now)
                    and account_binding(conn, payload["account_id"], payload["panel_id"]) == payload["version"])

    if not before_write():
        return MutationResult("definite_failure", {"not_applied_proven": True})
    adapter = database.get_panel_adapter_for_account(payload["account_id"])
    email, mode = payload["email"], payload["mode"]
    target = expected["target"]
    if mode in CONNECTION:
        from panel_adapters.xui_openapi import XUIOpenAPIAdapter
        if not isinstance(adapter, XUIOpenAPIAdapter) or not adapter.capabilities.supports("set_client_enabled"):
            return MutationResult("definite_failure", {"not_applied_proven": True})
        def check(client, inbound_ids):
            if _scope_digest(client, inbound_ids) != payload["scope_digest"]:
                return False
            actual = client_effect(client, account_id=payload["account_id"], panel_id=payload["panel_id"],
                                   identifier=email)
            return (actual and _eligible(actual, target["enabled"], int(clock()))
                    and exact_effect({**target, "enabled": not target["enabled"]}, actual)
                    and actual["used_bytes"] >= payload["before"]["used_bytes"] and before_write())
        if payload.get("underlying_pause"):
            from panel_adapters.base import MutationResult as AdapterFailure
            status = await adapter._update_status()
            if isinstance(status, AdapterFailure):
                return MutationResult("definite_failure", {**status.evidence, "not_applied_proven": True})
            # Change only the management layer. The final GET must still prove disabled.
            result = MutationResult("success", {})
        else:
            result = await adapter.set_client_enabled(email, target["enabled"], operation_id, before_write=check)
    elif mode in {"set_quota_bytes", "unlimited_quota", "reset_usage"}:
        traffic_mode = mode
        if mode == "unlimited_quota":
            # Both adapters accept an explicit unlimited mode for this workflow.
            traffic_mode = "unlimited"
        value = None if mode == "reset_usage" else target.get("quota_bytes")
        result = await adapter.set_traffic(email, traffic_mode, value, operation_id,
                                           before_write=before_write)
    else:
        result = await adapter.set_expiry(email, target["expires_at"], operation_id, before_write=before_write)
    receipt = mutation_receipt(result.evidence) if mode in CONNECTION else {}
    if node_application_unverified(result.evidence):
        return MutationResult("unknown", {**receipt, "reason": "node_apply_unverified", "node_apply_unverified": True})
    if result.state != "success":
        if result.state == "definite_failure" and result.evidence.get("network_call_made") is False:
            if result.evidence.get("stage") == "version":
                return MutationResult("definite_failure", {**result.evidence, "not_applied_proven": True})
            return MutationResult("definite_failure", {"not_applied_proven": True})
        return MutationResult("unknown", {**receipt, "reason": "panel_effect_unverified"})
    lookup = await adapter.get_client(email)
    observation = client_effect(lookup.client, account_id=payload["account_id"], panel_id=payload["panel_id"],
                                identifier=email) if lookup.state == "found" else None
    if (mode in CONNECTION and (not observation or not before_write()
            or _scope_digest(lookup.client, lookup.evidence.get("inbound_ids")) != payload["scope_digest"]
            or observation.get("used_bytes", -1) < payload["before"]["used_bytes"])):
        return MutationResult("unknown", {**receipt, "reason": "connection_readback_mismatch"})
    if exact_effect(target, observation) is None or "enabled" not in observation:
        return MutationResult("unknown", {**receipt, "reason": "panel_readback_mismatch"})
    return MutationResult("success", receipt, {**target, "enabled": observation["enabled"]})


async def confirm(ctx, nonce, *, clock=None, with_reason=False):
    clock = clock or time.time
    operation_id = _prepare(ctx, nonce, int(clock()))
    loop = asyncio.get_running_loop()

    def execute():
        with database.get_db() as conn:
            claim = claim_prepared(conn, operation_id=operation_id, clock=clock, lease_seconds=120,
                                   dispatch_origin=KIND)
            if claim and claim["state"] == "claimed":
                def send(payload):
                    coroutine = _panel_change(ctx, operation_id, claim["generation"], payload, claim["expected_effect"], clock)
                    future = asyncio.run_coroutine_threadsafe(coroutine, loop)
                    try:
                        return future.result(timeout=90)
                    except BaseException:
                        future.cancel()
                        raise
                dispatch_claimed(conn, claim=claim, dispatch=send, clock=clock)
            state = _finish(conn, operation_id, int(clock()))
            if not with_reason:
                return state
            reason = None
            if state == "definite_failure":
                saved = conn.execute("SELECT evidence_json FROM panel_operations WHERE operation_id=? "
                                     "AND actor_tg_id=? AND bot_id=?", (operation_id, ctx["actor_tg_id"],
                                                                       ctx["bot_id"])).fetchone()
                if saved:
                    reason = json.loads(saved[0] or "{}").get("reason")
            return state, reason

    return await run_in_thread(execute)
