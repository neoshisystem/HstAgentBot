"""Verify task ownership, failure visibility and thread completion at stop."""
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
import runtime_workers
import rep_bot


def test_worker_start_is_idempotent_and_stop_waits_for_cleanup(caplog):
    async def exercise():
        app = SimpleNamespace(bot_data={})
        started, cleaned = asyncio.Event(), asyncio.Event()

        async def worker():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        async def broken():
            raise ValueError("fixture")

        first = runtime_workers.start(app, [("running", worker), ("failed", broken)])
        assert runtime_workers.start(app, [("duplicate", worker)]) is first
        await started.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        failures = await runtime_workers.stop(app)
        assert cleaned.is_set()
        assert failures == [("failed", "ValueError")]
        assert all(task.done() for task in first["tasks"])
        assert await runtime_workers.stop(app) == []
        assert runtime_workers.KEY not in app.bot_data

    asyncio.run(exercise())
    assert "failed" in caplog.text and "ValueError" in caplog.text


def test_cancelled_worker_waits_for_its_active_thread():
    started, release, finished = Event(), Event(), Event()
    def thread():
        started.set()
        release.wait(timeout=3)
        finished.set()

    async def exercise():
        task = asyncio.create_task(runtime_workers.run_in_thread(thread))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(exercise())


def test_application_workers_share_one_central_set(monkeypatch):
    async def idle(*args):
        await asyncio.Event().wait()

    for name in ("watchdog_worker", "backup_document_worker", "account_rotation_worker",
                 "paid_renewal_worker", "operational_report_worker", "receipt_notification_worker",
                 "paid_renewal_notice_worker", "inventory_staging_cleanup_worker", "draft_cleanup_worker"):
        monkeypatch.setattr(rep_bot, name, idle)

    async def exercise():
        primary, seller = SimpleNamespace(bot_data={}), SimpleNamespace(bot_data={})
        first = rep_bot._start_application_workers(primary)
        rep_bot._start_application_workers(primary)
        second = rep_bot._start_application_workers(seller, central=False)
        assert len(first["tasks"]) == 9
        assert "inventory-staging-cleanup" in {task.get_name() for task in first["tasks"]}
        assert "inventory-staging-cleanup" not in {task.get_name() for task in second["tasks"]}
        assert len(second["tasks"]) == 3
        await rep_bot._stop_application_workers(seller)
        await rep_bot._stop_application_workers(primary)
        assert all(task.done() for task in first["tasks"] + second["tasks"])

    asyncio.run(exercise())


def test_cancel_waits_for_the_active_async_cycle():
    async def exercise():
        started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def cycle():
            started.set()
            await release.wait()
            completed.set()

        task = asyncio.create_task(runtime_workers.finish_on_cancel(cycle()))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert completed.is_set()

    asyncio.run(exercise())
