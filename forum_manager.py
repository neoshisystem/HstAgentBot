"""Idempotent Telegram forum-topic provisioning with timeout-safe repair state."""
from __future__ import annotations

import logging
import sqlite3
from typing import Any, Iterable

import config
import database

logger = logging.getLogger("HstAgentBot.Forum")

TOPIC_TITLES = {
    # --- standard report topics provisioned by the settings centre ---
    "operational_logs": "📋 گزارش عملیات و لاگ‌ها",
    "rep_activity": "👥 فعالیت نمایندگان",
    "buyreport": "گزارش خرید",
    "otherservice": "سایر خدمات",
    "pendingreceipts": "🧾 تایید فیش‌ها و امور مالی",
    "paymentreport": "گزارش پرداخت",
    "reporttest": "گزارش آزمایشی",
    "supportreport": "🎫 تیکت‌ها و گزارش تخلف",
    "errorreport": "خطاها",
    "reportcron": "گزارش زمان‌بندی",
    "reportnight": "گزارش شبانه",
    "backupfile": "💾 پشتیبان‌گیری دیتابیس",
    "errorlogs": "🚨 رادار خطاهای سیستمی",
}


# topic_key -> (Persian title, system_settings key that stores its thread id)
STANDARD_TOPICS: tuple[tuple[str, str, str], ...] = (
    ("operational_logs", "📋 گزارش عملیات و لاگ‌ها", "operational_logs_topic_id"),
    ("pendingreceipts", "🧾 تایید فیش‌ها و امور مالی", "pending_receipts_topic_id"),
    ("backupfile", "💾 پشتیبان‌گیری دیتابیس", "backups_topic_id"),
    ("rep_activity", "👥 فعالیت نمایندگان", "rep_logs_topic_id"),
    ("supportreport", "🎫 تیکت‌ها و گزارش تخلف", "support_tickets_topic_id"),
    ("errorlogs", "🚨 رادار خطاهای سیستمی", "error_logs_topic_id"),
)

STANDARD_TOPIC_KEYS = tuple(key for key, _title, _setting in STANDARD_TOPICS)


class ForumError(ValueError):
    """Forum registration or provisioning cannot be completed safely."""


def normalize_group_chat_id(value: Any) -> int:
    """Canonicalise a configured group id to Telegram's signed supergroup form.

    Operators routinely paste the bare ``100…`` id without the leading minus.
    ``1004377897090`` is not a chat Telegram will accept, so it must become
    ``-1004377897090``; a plain positive group id becomes negative too. ``0``
    keeps its meaning of "not configured".
    """
    if isinstance(value, bool) or value is None:
        raise ForumError("group id must be an integer")
    text = str(value).strip().replace(" ", "").replace("\u200c", "")
    if not text:
        raise ForumError("group id must be an integer")
    try:
        number = int(text)
    except (TypeError, ValueError):
        raise ForumError("group id must be an integer") from None
    if number == 0:
        return 0
    return -abs(number)


def _chat_id(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ForumError(f"{name} must be a non-zero Telegram chat integer")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ForumError(f"{name} must be a non-zero Telegram chat integer") from None
    if result == 0:
        raise ForumError(f"{name} must be a non-zero Telegram chat integer")
    return result


def _field(value: Any, name: str, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _positive(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ForumError(f"{name} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise ForumError(f"{name} must be a positive integer") from None
    if result <= 0:
        raise ForumError(f"{name} must be a positive integer")
    return result


def check_forum_permissions(api: Any, group_chat_id: int, *, bot_id: int | None = None) -> dict[str, Any]:
    """Verify forum and bot rights; supergroups do not require can_post_messages."""
    chat_id = _chat_id(group_chat_id, "group_chat_id")
    try:
        chat = api.get_chat(chat_id=chat_id)
        if bot_id is None:
            me = api.get_me()
            bot_id = _positive(_field(_field(me, "result", me), "id"), "bot_id")
        else:
            bot_id = _positive(bot_id, "bot_id")
        member = api.get_chat_member(chat_id=chat_id, user_id=bot_id)
    except Exception as exc:
        return {"allowed": False, "reason": "telegram_permission_check_failed",
                "error_type": type(exc).__name__}

    chat_type = str(_field(chat, "type", ""))
    if not bool(_field(chat, "is_forum", False)):
        return {"allowed": False, "reason": "chat_is_not_a_forum"}
    if chat_type not in {"supergroup", "channel"}:
        return {"allowed": False, "reason": "unsupported_forum_chat_type"}
    status = str(_field(member, "status", ""))
    if status not in {"administrator", "creator"}:
        return {"allowed": False, "reason": "bot_is_not_forum_administrator"}
    if not bool(_field(member, "can_manage_topics", False)):
        return {"allowed": False, "reason": "can_manage_topics_required"}
    if not bool(_field(member, "can_pin_messages", False)):
        return {"allowed": False, "reason": "can_pin_messages_required"}
    # Telegram exposes can_post_messages for channels. It is not a supergroup
    # permission and therefore must not be treated as mandatory there.
    if chat_type == "channel" and not bool(_field(member, "can_post_messages", False)):
        return {"allowed": False, "reason": "can_post_messages_required_for_channel"}
    return {"allowed": True, "reason": None, "bot_id": bot_id,
            "chat_id": chat_id, "chat_type": chat_type}


def _topic_thread_id(result: Any) -> int:
    value = _field(_field(result, "result", result), "message_thread_id")
    return _positive(value, "message_thread_id")


_TOPIC_UNCHANGED_MARKERS = ("topic_not_modified", "not modified")


def _is_topic_unchanged(exc: BaseException) -> bool:
    """True when Telegram refused the edit only because nothing changed.

    ``editForumTopic`` answers ``400 Bad Request: TOPIC_NOT_MODIFIED`` whenever
    the topic already carries the requested name. That is the steady state on
    every restart after the first successful provision, so it must be recorded
    as a verified-unchanged outcome rather than ``edit_failed``.
    """
    return any(marker in str(exc).strip().casefold() for marker in _TOPIC_UNCHANGED_MARKERS)


def sync_report_topics(
    conn: sqlite3.Connection,
    api: Any,
    *,
    bot_id: int,
    group_chat_id: int,
    now: int,
    owner_key: str = "root",
    generation: int = 1,
    topic_keys: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Create missing topics once; ambiguous creates become UNKNOWN/manual repair.

    The creating intent is committed before Telegram is called.  This function
    never lists all topics and never creates a second topic for UNKNOWN/creating
    rows.  Existing known threads are edited in place.
    """
    selected_bot = _positive(bot_id, "bot_id")
    chat_id = _chat_id(group_chat_id, "group_chat_id")
    if isinstance(now, bool) or not isinstance(now, int) or now < 0:
        raise ForumError("now must be a non-negative epoch-seconds integer")
    if not isinstance(owner_key, str) or not owner_key.strip() or len(owner_key) > 120:
        raise ForumError("owner_key is invalid")
    if conn.in_transaction:
        raise ForumError("sync_report_topics requires an idle connection")
    permission = check_forum_permissions(api, chat_id, bot_id=selected_bot)
    if not permission["allowed"]:
        raise ForumError(str(permission["reason"]))

    keys = tuple(TOPIC_TITLES) if topic_keys is None else tuple(topic_keys)
    outcomes: list[dict[str, Any]] = []
    for key in keys:
        if key not in TOPIC_TITLES:
            raise ForumError(f"unknown report topic key: {key}")
        title = TOPIC_TITLES[key]
        cursor = conn.execute(
            "INSERT INTO forum_topics(owner_key,bot_id,group_chat_id,generation,"
            "topic_key,title_fa,thread_id,state,updated_at) "
            "VALUES(?,?,?,?,?,?,NULL,'creating',?) "
            "ON CONFLICT(owner_key,bot_id,group_chat_id,generation,topic_key) DO NOTHING",
            (owner_key, selected_bot, chat_id, int(generation), key, title, now),
        )
        inserted = cursor.rowcount == 1
        conn.commit()  # Durable intent before the external API request.
        row = conn.execute(
            "SELECT id,thread_id,state,title_fa FROM forum_topics WHERE owner_key=? AND bot_id=? "
            "AND group_chat_id=? AND generation=? AND topic_key=?",
            (owner_key, selected_bot, chat_id, int(generation), key),
        ).fetchone()
        if row is None:
            raise ForumError("forum topic intent disappeared")
        thread_id = row["thread_id"]
        state = str(row["state"])

        if thread_id is not None and state == "active":
            # The database row may have been provisioned under an older title.
            # Avoid sending the edit when it already matches; if Telegram still
            # replies TOPIC_NOT_MODIFIED, treat that as a verified unchanged
            # state rather than an operational failure.
            if str(row["title_fa"] or "") == title:
                outcomes.append({"topic_key": key, "state": "active",
                                 "thread_id": int(thread_id), "action": "unchanged"})
                continue
            try:
                api.edit_forum_topic(chat_id=chat_id, message_thread_id=int(thread_id), name=title)
                conn.execute(
                    "UPDATE forum_topics SET title_fa=?,updated_at=? WHERE id=? AND state='active'",
                    (title, now, int(row["id"])),
                )
                conn.commit()
                outcomes.append({"topic_key": key, "state": "active",
                                 "thread_id": int(thread_id), "action": "edited"})
            except Exception as exc:
                if _is_topic_unchanged(exc):
                    conn.execute(
                        "UPDATE forum_topics SET title_fa=?,updated_at=? WHERE id=? AND state='active'",
                        (title, now, int(row["id"])),
                    )
                    conn.commit()
                    outcomes.append({"topic_key": key, "state": "active",
                                     "thread_id": int(thread_id), "action": "unchanged"})
                else:
                    outcomes.append({"topic_key": key, "state": "active",
                                     "thread_id": int(thread_id), "action": "edit_failed",
                                     "error_type": type(exc).__name__})
            continue

        if not inserted:
            # A process may have died after persisting "creating".  It is
            # ambiguous whether Telegram created the remote topic; never retry.
            if state == "creating":
                conn.execute(
                    "UPDATE forum_topics SET state='unknown',updated_at=? WHERE id=? AND state='creating'",
                    (now, int(row["id"])),
                )
                conn.commit()
                state = "unknown"
            outcomes.append({"topic_key": key, "state": state,
                             "action": "manual_repair_required"})
            continue

        try:
            response = api.create_forum_topic(chat_id=chat_id, name=title)
            created_thread_id = _topic_thread_id(response)
        except Exception as exc:
            conn.execute(
                "UPDATE forum_topics SET state='unknown',updated_at=? WHERE id=? AND state='creating'",
                (now, int(row["id"])),
            )
            conn.commit()
            outcomes.append({"topic_key": key, "state": "unknown",
                             "action": "manual_repair_required",
                             "error_type": type(exc).__name__})
            continue

        conn.execute(
            "UPDATE forum_topics SET thread_id=?,state='active',updated_at=? "
            "WHERE id=? AND state='creating' AND thread_id IS NULL",
            (created_thread_id, now, int(row["id"])),
        )
        conn.commit()
        outcomes.append({"topic_key": key, "state": "active",
                         "thread_id": created_thread_id, "action": "created"})
    # A competing sync may have resolved a creating intent while the API call
    # was in progress. Publish only the state that survived the database update.
    for outcome in outcomes:
        stored = conn.execute(
            "SELECT state,thread_id FROM forum_topics WHERE owner_key=? AND bot_id=? "
            "AND group_chat_id=? AND generation=? AND topic_key=?",
            (owner_key, selected_bot, chat_id, int(generation), outcome["topic_key"]),
        ).fetchone()
        if stored is None:
            raise ForumError("forum topic intent disappeared")
        if stored["state"] != outcome["state"] or (
            outcome.get("thread_id") is not None and stored["thread_id"] != outcome["thread_id"]
        ):
            outcome.update(state=stored["state"], action="manual_repair_required")
            outcome.pop("thread_id", None)
            if stored["state"] == "active" and stored["thread_id"] is not None:
                outcome.update(thread_id=int(stored["thread_id"]), action="unchanged")
    return outcomes


def provision_standard_topics(
    conn: sqlite3.Connection,
    api: Any,
    *,
    bot_id: int,
    group_chat_id: int,
    now: int,
    owner_key: str = "root",
) -> dict[str, Any]:
    """Create the five standard report topics and return their real thread ids.

    ``sync_report_topics`` already commits a durable ``creating`` intent before
    every Telegram call, so a retry can never duplicate a topic. This wrapper
    only adds the mapping from each provisioned topic to the ``system_settings``
    key the routing layer reads.
    """
    outcomes = sync_report_topics(
        conn, api, bot_id=bot_id, group_chat_id=group_chat_id, now=now,
        owner_key=owner_key, topic_keys=STANDARD_TOPIC_KEYS,
    )
    by_key = {str(item.get("topic_key")): item for item in outcomes}
    settings: dict[str, str] = {}
    for topic_key, _title, setting_key in STANDARD_TOPICS:
        item = by_key.get(topic_key) or {}
        thread_id = item.get("thread_id")
        if item.get("state") == "active" and isinstance(thread_id, int) and thread_id > 0:
            settings[setting_key] = str(thread_id)
    return {
        "outcomes": outcomes,
        "settings": settings,
        "active": sum(1 for item in outcomes if item.get("state") == "active"),
        "total": len(outcomes),
    }


def resolve_topic_destination(
    topic_key: str, *, conn: sqlite3.Connection | None = None, owner_key: str = "root",
) -> tuple[int, int] | tuple[None, None]:
    """Resolve ``(group_chat_id, thread_id)`` for a topic AT SEND TIME.

    Require an active topic binding for the configured group and registered bot.
    """
    key = str(topic_key or "").strip()
    setting_key = dict((k, sk) for k, _t, sk in STANDARD_TOPICS).get(key)
    if not setting_key:
        return None, None
    own = conn is None
    handle = None
    try:
        if own:
            handle = database.get_db()
            conn = handle.__enter__()
        group_id = database.get_main_group_id()
        if not group_id:
            return None, None
        group_id = normalize_group_chat_id(group_id)
        if not group_id:
            return None, None
        rows = conn.execute(
            "SELECT f.thread_id,f.state FROM forum_topics f JOIN bot_registry b ON b.bot_id=f.bot_id "
            "WHERE f.owner_key=? AND f.topic_key=? AND f.group_chat_id=? AND b.status='active' "
            "AND ((?='root' AND b.is_primary=1 AND b.rep_id IS NULL) "
            "OR (?='rep:'||b.rep_id AND b.is_primary=0)) "
            "ORDER BY f.generation DESC,f.updated_at DESC LIMIT 1",
            (str(owner_key), key, group_id, str(owner_key), str(owner_key)),
        ).fetchall()
        if not rows or rows[0]["state"] != "active" or rows[0]["thread_id"] is None:
            return None, None
        thread_id = int(rows[0]["thread_id"])
        if thread_id <= 0:
            return None, None
        return int(group_id), int(thread_id)
    except Exception:
        logger.debug("Topic destination resolution failed for %s", key, exc_info=True)
        return None, None
    finally:
        if own and handle is not None:
            try:
                handle.__exit__(None, None, None)
            except Exception:
                pass


__all__ = [
    "ForumError", "TOPIC_TITLES", "STANDARD_TOPICS", "STANDARD_TOPIC_KEYS",
    "check_forum_permissions", "sync_report_topics", "provision_standard_topics",
    "normalize_group_chat_id", "resolve_topic_destination",
]
