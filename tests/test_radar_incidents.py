"""SQLite and entry-point regression tests for the sanitized Radar."""
import asyncio
from contextlib import contextmanager
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import radar_incidents


class TestRadar(unittest.TestCase):
    def setUp(self):
        self.uri = "file:radar-test?mode=memory&cache=shared"
        self.keep = sqlite3.connect(self.uri, uri=True)
        self.addCleanup(self.keep.close)
        self.send = AsyncMock()

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.uri, uri=True)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def test_episode_reopens_connection_and_deduplicates_by_bot(self):
        with self.connection() as conn:
            first, notify = radar_incidents.observe(conn, 11, "polling_transport", "poll", 100,
                                                     destination=(-1001, 7))
        self.assertTrue(notify)
        with self.connection() as conn:
            second, notify = radar_incidents.observe(conn, 11, "polling_transport", "poll", 101,
                                                      destination=(-1001, 7))
            other, other_notice = radar_incidents.observe(conn, 12, "polling_transport", "poll", 101,
                                                           destination=(-1001, 7))
            self.assertIsNone(radar_incidents.lookup(conn, 12, first[0]))
        self.assertFalse(notify)
        self.assertTrue(other_notice)
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[0], other[0])
        self.assertEqual(second[4:], (2, "open"))

    def test_schema_upgrade_preserves_legacy_episode(self):
        with self.connection() as conn:
            conn.execute("CREATE TABLE radar_episodes (tracking_id TEXT PRIMARY KEY, bot_id INTEGER NOT NULL,"
                         " category TEXT NOT NULL, operation TEXT NOT NULL, first_at INTEGER NOT NULL,"
                         " last_at INTEGER NOT NULL, occurrences INTEGER NOT NULL,"
                         " notice_claimed INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open')")
            conn.execute("CREATE UNIQUE INDEX radar_open_scope ON radar_episodes(bot_id,category,operation)"
                         " WHERE status='open'")
            conn.execute("INSERT INTO radar_episodes VALUES"
                         "('legacy',11,'application','message',100,101,2,1,'open')")
            radar_incidents.ensure_schema(conn)
            radar_incidents.ensure_schema(conn)
            self.assertEqual(radar_incidents.lookup(conn, 11, "legacy")[4:], (2, "open"))
            first, notify = radar_incidents.observe(conn, 11, "application", "message", 200,
                                                     fingerprint="RuntimeError:unclassified",
                                                     destination=(-1001, 7))
            self.assertNotEqual(first[0], "legacy")
            self.assertTrue(notify)

    def test_missing_destination_does_not_claim_notice(self):
        with self.connection() as conn:
            first, notify = radar_incidents.observe(conn, 11, "application", "message", 100,
                                                     destination=None)
            second, ready = radar_incidents.observe(conn, 11, "application", "message", 101,
                                                     destination=(-1001, 7))
        self.assertFalse(notify)
        self.assertTrue(ready)
        self.assertEqual(first[0], second[0])

    def test_handler_catalog_sanitizes_and_does_not_resend_unknown_notice(self):
        import rep_bot

        def context(exc):
            return SimpleNamespace(error=exc, bot_data={}, bot=SimpleNamespace(id=11, send_message=self.send))

        forum = SimpleNamespace(resolve_topic_destination=lambda _: (-1001, 7))
        source = {"__name__": "telegram._bot", "NetworkError": rep_bot.NetworkError}
        exec("def get_updates():\n    raise NetworkError('PRIVATE-PAYLOAD')", source)
        try:
            source["get_updates"]()
        except rep_bot.NetworkError as exc:
            polling = exc
        self.send.side_effect = TimeoutError("PRIVATE-TRANSPORT")
        with patch.dict(sys.modules, {"forum_manager": forum}), patch.object(rep_bot.database, "get_db", self.connection):
            asyncio.run(rep_bot._v52_error_handler(None, context(polling)))
            self.send.side_effect = None
            asyncio.run(rep_bot._v52_error_handler(None, context(polling)))
            asyncio.run(rep_bot._v52_error_handler(None, context(rep_bot.BadRequest("PRIVATE-REQUEST"))))
        self.assertEqual(self.send.await_count, 2)
        messages = [call.kwargs for call in self.send.await_args_list]
        self.assertIn(radar_incidents.TITLES["polling_transport"], messages[0]["text"])
        self.assertIn(radar_incidents.TITLES["telegram_request"], messages[1]["text"])
        self.assertNotIn("PRIVATE-", repr(messages))
        with self.connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT occurrences,status FROM radar_episodes WHERE category='polling_transport'"
            ).fetchone(), (2, "open"))

    def test_review_uses_private_root_and_exact_bot_binding(self):
        import rep_bot

        with self.connection() as conn:
            episode, _ = radar_incidents.observe(conn, 11, "application", "message", 100,
                                                  destination=None)
        reply = AsyncMock()

        def guard(conn, actor):
            if actor["actor_tg_id"] != 9:
                raise PermissionError

        def review(uid, kind, bot):
            update = SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                                     effective_chat=SimpleNamespace(id=uid, type=kind),
                                     effective_message=SimpleNamespace(reply_text=reply))
            context = SimpleNamespace(args=[episode[0]], bot=SimpleNamespace(id=bot))
            asyncio.run(rep_bot.radarreview_cmd(update, context))

        with patch.dict(sys.modules, {"authorization_policy": SimpleNamespace(require_root=guard)}), \
                patch.object(rep_bot.database, "get_db", self.connection):
            review(9, "group", 11)
            review(8, "private", 11)
            self.assertEqual(reply.await_count, 0)
            review(9, "private", 12)
            self.assertNotIn(episode[0], reply.await_args.args[0])
            review(9, "private", 11)
            self.assertIn(episode[0], reply.await_args.args[0])
            self.assertIn("باز", reply.await_args.args[0])


    def test_name_error_customer_links_are_private_verified_and_separate(self):
        import rep_bot

        with self.connection() as conn:
            conn.execute("CREATE TABLE bot_users (telegram_id INTEGER PRIMARY KEY, role TEXT)")
            conn.execute("CREATE TABLE bot_registry (bot_id INTEGER PRIMARY KEY, status TEXT)")
            conn.executemany("INSERT INTO bot_users VALUES(?, 'end_user')", [(501101,), (501102,), (501103,)])
            conn.execute("INSERT INTO bot_registry VALUES(11,'active')")

        def current(conn, actor_id, *, bot_id):
            if bot_id != 11 or actor_id not in {501101, 501102}:
                raise PermissionError

        def require_root(conn, actor):
            if actor["actor_tg_id"] != 9:
                raise PermissionError

        def emit(uid, kind="private", is_bot=False):
            actor = SimpleNamespace(id=uid, is_bot=is_bot)
            update = SimpleNamespace(effective_user=actor,
                                     effective_chat=SimpleNamespace(id=uid, type=kind),
                                     message=SimpleNamespace(text="PRIVATE-MESSAGE"))
            context = SimpleNamespace(bot=SimpleNamespace(id=11, send_message=self.send),
                                      error=NameError("PRIVATE-NAME"))
            asyncio.run(rep_bot._v52_error_handler(update, context))

        reply = AsyncMock()

        def review(tracking, uid=9, bot=11, kind="private", action=None):
            update = SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                                     effective_chat=SimpleNamespace(id=uid, type=kind),
                                     effective_message=SimpleNamespace(reply_text=reply))
            context = SimpleNamespace(args=[tracking] + ([action] if action else []), bot=SimpleNamespace(id=bot))
            asyncio.run(rep_bot.radarreview_cmd(update, context))

        fake = {"forum_manager": SimpleNamespace(resolve_topic_destination=lambda _: (-1001, 7)),
                "authorization_policy": SimpleNamespace(require_root=require_root, current=current)}
        with patch.dict(sys.modules, fake), patch.object(rep_bot.database, "get_db", self.connection), \
                self.assertLogs(rep_bot.logger, level="WARNING") as logs:
            emit(501101)
            emit(501102)
            emit(501102)
            emit(501103)  # Rejected by current bot admission.
            emit(501104)  # No durable user.
            emit(501101, "group")
            emit(501102, is_bot=True)
            with self.connection() as conn:
                tracking, status, observations = conn.execute(
                    "SELECT tracking_id,status,occurrences FROM radar_episodes WHERE category='name_error'"
                ).fetchone()
                rows = conn.execute(
                    "SELECT customer_id,occurrences FROM radar_customer_links ORDER BY customer_id"
                ).fetchall()
            self.assertEqual((status, observations), ("open", 7))
            self.assertEqual(rows, [(501101, 1), (501102, 2)])
            self.assertEqual(self.send.await_count, 1)
            public = self.send.await_args.kwargs["text"] + "\n".join(logs.output)
            self.assertIn("نام تعریف‌نشده", public)
            self.assertNotIn("PRIVATE-", public)
            for uid in (501101, 501102, 501103, 501104):
                self.assertNotIn(str(uid), public)
            review(tracking, kind="group")
            review(tracking, uid=8, action="ack")
            self.assertEqual(reply.await_count, 0)
            review(tracking, bot=12, action="ack")
            self.assertNotIn(str(501101), reply.await_args.args[0])
            review(tracking, action="ack")
            review(tracking, action="ack")
            private = reply.await_args.args[0]
            self.assertIn("501101 · 1", private)
            self.assertIn("501102 · 2", private)
            self.assertNotIn("501103", private)
            self.assertIn("بازیابی تأیید نشده", private)
            with self.connection() as conn:
                self.assertEqual(conn.execute("SELECT status FROM radar_episodes").fetchone()[0], "open")
                self.assertEqual(conn.execute("SELECT count(*) FROM radar_acknowledgements").fetchone()[0], 1)
                self.assertEqual(conn.execute(
                    "SELECT action FROM radar_private_audit ORDER BY id"
                ).fetchall(), [("acknowledge",), ("review",)])


    def test_radar_followup_opens_existing_profile_and_returns_to_exact_incident(self):
        import rep_bot
        import v52_router

        with self.connection() as conn:
            conn.execute("CREATE TABLE bot_users (telegram_id INTEGER PRIMARY KEY, role TEXT)")
            conn.execute("CREATE TABLE bot_registry (bot_id INTEGER PRIMARY KEY, status TEXT)")
            conn.executemany("INSERT INTO bot_users VALUES(?, 'end_user')", [(501201,), (501202,), (501203,)])
            conn.execute("INSERT INTO bot_registry VALUES(11,'active')")
            episode, _ = radar_incidents.observe(conn, 11, "application", "message", 100)
            conn.executemany("INSERT INTO radar_customer_links VALUES(?,?,1)",
                             [(episode[0], 501201), (episode[0], 501202)])
        permitted = {501201, 501202}
        snapshots = []

        def current(conn, uid, *, bot_id):
            if uid not in permitted or bot_id != 11:
                raise PermissionError

        def require_root(conn, actor):
            if actor["actor_tg_id"] != 9:
                raise PermissionError

        def profile(uid, *, allow_management):
            snapshots.append((uid, allow_management))
            return "existing profile", []

        def press(data, *, actor=9, chat_type="private", bot=11):
            route = v52_router.route_callback(data)
            assert route.scope == "root DM"
            self.assertLessEqual(len(data.encode()), 64)
            query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
            update = SimpleNamespace(effective_user=SimpleNamespace(id=actor),
                                     effective_chat=SimpleNamespace(id=actor, type=chat_type),
                                     callback_query=query)
            ctx = SimpleNamespace(bot=SimpleNamespace(id=bot))
            self.assertTrue(asyncio.run(rep_bot._dispatch_v52_callback(update, ctx)))
            return query

        fake = {"authorization_policy": SimpleNamespace(require_root=require_root, current=current),
                "profile_360": SimpleNamespace(build_profile_page=profile)}
        with patch.dict(sys.modules, fake), patch.object(rep_bot.database, "get_db", self.connection), \
                patch.object(rep_bot.authz, "allowed", return_value=True):
            incident = f"v52:ri:{episode[0]}"
            card = press(incident)
            rows = card.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
            routes = [row[0].callback_data for row in rows]
            self.assertEqual(routes, [f"v52:rp:{episode[0]}:501201", f"v52:rp:{episode[0]}:501202"])
            profile_card = press(routes[0])
            self.assertEqual(profile_card.edit_message_text.await_args.args[0], "existing profile")
            back = profile_card.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(back[0][0].callback_data, incident)
            self.assertIn(episode[0], press(back[0][0].callback_data).edit_message_text.await_args.args[0])
            permitted.remove(501202)
            missing = f"v52:rp:{episode[0]}:501203"
            for reply in (press(routes[1]), press(missing), press(routes[0], bot=12),
                          press(routes[0], actor=10), press(routes[0], chat_type="group")):
                self.assertEqual(reply.edit_message_text.await_count, 0)
            self.assertEqual(snapshots, [(501201, False)])
        with self.connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT action FROM radar_private_audit ORDER BY id"
            ).fetchall(), [("review",), ("profile",), ("review",)])
