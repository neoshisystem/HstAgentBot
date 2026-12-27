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
