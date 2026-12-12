"""Registry-driven, isolated Telegram Applications on one lifecycle event loop."""
from __future__ import annotations
import asyncio
import hashlib
import inspect
import sqlite3
from weakref import WeakKeyDictionary
from typing import Any, Callable
from telegram.ext import Application
from crypto_store import CryptoStoreError, decrypt_secret


class MultiBotRuntimeError(RuntimeError):
    """A registered bot could not be started or stopped safely."""


_ACTIVE: dict[int, dict[str, Any]] = {}
_LOCKS = WeakKeyDictionary()
import config

RECONCILE_SECONDS = config.BOT_REGISTRY_RECONCILE_SECONDS


def _lock():
    loop = asyncio.get_running_loop()
    return _LOCKS.setdefault(loop, asyncio.Lock())


async def _await(value):
    return await value if inspect.isawaitable(value) else value


def _construct(token, application_factory):
    if not isinstance(token, str) or not token:
        raise MultiBotRuntimeError("decrypted bot token is empty")
    return (Application.builder().token(token).build() if application_factory is None
            else application_factory(token))


def _configure(application, *, bot_id, database, scheduler, handler_factory):
    if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id <= 0:
        raise MultiBotRuntimeError("bot_id must be a positive integer")
    if not isinstance(getattr(application, "bot_data", None), dict):
        raise MultiBotRuntimeError("Application has no independent bot_data mapping")
    application.bot_data.update(bot_id=bot_id, database=database, scheduler=scheduler)
    handlers = handler_factory(application, bot_id)
    if handlers is not None:
        selected = handlers if isinstance(handlers, (list, tuple, set)) else (handlers,)
        for handler in selected:
            application.add_handler(handler)


def build_bot_application(token, *, bot_id, database, scheduler, handler_factory,
                          application_factory=None):
    """Construct and configure an Application (the runtime owns it before configuration)."""
    application = _construct(token, application_factory)
    _configure(application, bot_id=bot_id, database=database, scheduler=scheduler,
               handler_factory=handler_factory)
    return application


async def _stop(bot_id, record):
    """Clear each phase only after successful cleanup; retain ownership on uncertainty."""
    if record.get("stopped"):
        return
    if record["loop"] is not asyncio.get_running_loop():
        raise MultiBotRuntimeError("Application lifecycle must stay on its owning event loop")
    record["cleanup_pending"] = True
    app, flags = record["application"], record["flags"]
    updater = getattr(app, "updater", None)
    if flags.get("polling"):
        if updater is not None and getattr(updater, "running", None) is not False:
            await _await(updater.stop())
        flags["polling"] = False
    if flags.get("workers"):
        await _await(record["worker_stop"](app))
        flags["workers"] = False
    if flags.get("started"):
        if getattr(app, "running", None) is not False:
            await _await(app.stop())
        flags["started"] = False
    if flags.get("initialized"):
        # PTB Application.shutdown returns early when initialize failed part-way.
        partial = getattr(app, "_initialized", None) is False
        await _await(app.shutdown())
        if partial:
            bot = getattr(app, "bot", None)
            # PTB 21/22 can return early from Bot.shutdown too if request
            # initialization failed. Close those partially initialized transports.
            requests_ready = getattr(bot, "_requests_initialized",
                                     getattr(bot, "_initialized", False))
            requests = () if requests_ready else getattr(bot, "_request", ())
            for component in (getattr(app, "update_processor", None), updater, bot, *requests):
                shutdown = getattr(component, "shutdown", None)
                if callable(shutdown):
                    await _await(shutdown())
        flags["initialized"] = False
    record["stopped"] = True
    if _ACTIVE.get(bot_id) is record:
        del _ACTIVE[bot_id]


async def run_registered_bots(
    conn: sqlite3.Connection, *, database: Any, scheduler: Any,
    handler_factory: Callable[..., Any], application_factory=None,
    runtime=None, worker_start=None, worker_stop=None, startup_hook=None,
) -> dict[str, Any]:
    """Reconcile active status and current credential under the lifecycle lock."""
    async with _lock():
        if runtime is None:
            runtime = {}
        runtime.update(applications={}, records=dict(_ACTIVE), started_bot_ids=[], failed_bot_ids=[],
                       failures={}, scheduler=scheduler, database=database, stopped=False)
        desired = {int(row["bot_id"]): row["token_cipher"] for row in conn.execute(
            "SELECT bot_id,token_cipher FROM bot_registry WHERE status='active' ORDER BY bot_id"
        ).fetchall()}
        for bot_id in sorted(set(desired) | set(_ACTIVE)):
            current = _ACTIVE.get(bot_id)
            token = fingerprint = None
            error = None
            if bot_id in desired:
                try:
                    token = decrypt_secret(desired[bot_id], "hstagent/columns/v1")
                    if not isinstance(token, str) or not token:
                        raise MultiBotRuntimeError("registered credential is empty")
                    fingerprint = hashlib.sha256(token.encode()).digest()
                except (CryptoStoreError, TypeError, ValueError, MultiBotRuntimeError):
                    error = "MultiBotRuntimeError"
            if current is not None:
                if current["loop"] is not asyncio.get_running_loop():
                    raise MultiBotRuntimeError("Application lifecycle must stay on its owning event loop")
                if (current.get("cleanup_pending") or bot_id not in desired or error
                        or current["fingerprint"] != fingerprint):
                    try:
                        await _stop(bot_id, current)
                        runtime["records"].pop(bot_id, None)
                        current = None
                    except Exception as exc:
                        error = type(exc).__name__
            if bot_id in desired and error is None and current is None:
                record = None
                try:
                    app = _construct(token, application_factory)
                    if any(r["application"] is app for r in _ACTIVE.values()):
                        raise MultiBotRuntimeError("application factory reused an owned Application")
                    record = dict(application=app, flags={"initialized": True}, stopped=False, cleanup_pending=False,
                                  fingerprint=fingerprint, loop=asyncio.get_running_loop(),
                                  worker_stop=worker_stop)
                    # Own the instance before handlers or any asynchronous startup phase.
                    _ACTIVE[bot_id] = record
                    runtime["records"][bot_id] = record
                    _configure(app, bot_id=bot_id, database=database, scheduler=scheduler,
                               handler_factory=handler_factory)
                    if getattr(app, "user_data", None) is None or getattr(app, "updater", None) is None:
                        raise MultiBotRuntimeError("Application lacks isolated state or polling updater")
                    flags = record["flags"]
                    flags["initialized"] = True
                    await _await(app.initialize())
                    if int(app.bot.id) != bot_id:
                        raise MultiBotRuntimeError("initialized Telegram identity differs from registry")
                    if startup_hook is not None:
                        await _await(startup_hook(app, bot_id))
                    flags["started"] = True
                    await _await(app.start())
                    flags["polling"] = True
                    await _await(app.updater.start_polling(drop_pending_updates=False))
                    if worker_start is not None:
                        if worker_stop is None:
                            raise MultiBotRuntimeError("worker lifecycle requires a stop hook")
                        flags["workers"] = True
                        await _await(worker_start(app, bot_id))
                    current = record
                except BaseException as exc:
                    error = type(exc).__name__
                    if record is not None:
                        try:
                            await _stop(bot_id, record)
                            runtime["records"].pop(bot_id, None)
                        except Exception:
                            pass  # The record and phase flags remain owned for the next retry.
                    if not isinstance(exc, Exception):
                        raise
            owned = _ACTIVE.get(bot_id)
            if owned is not None:
                runtime["records"][bot_id] = owned
            if error is not None:
                runtime["failed_bot_ids"].append(bot_id)
                runtime["failures"][bot_id] = error
            elif current is not None and bot_id in desired:
                runtime["applications"][bot_id] = current["application"]
                runtime["started_bot_ids"].append(bot_id)
        return runtime


async def stop_registered_bots(runtime):
    """Stop owned applications, including partial starts; retry failed phases in place."""
    async with _lock():
        stopped, failed, replayed = [], {}, True
        for bot_id, record in list(runtime.get("records", {}).items()):
            replayed = replayed and bool(record.get("stopped"))
            try:
                await _stop(bot_id, record)
                stopped.append(bot_id)
            except Exception as exc:
                failed[bot_id] = type(exc).__name__
        runtime["stopped"] = not failed
        return {"stopped_bot_ids": stopped, "failed": failed, "replayed": replayed}


__all__ = ["MultiBotRuntimeError", "build_bot_application", "run_registered_bots",
           "stop_registered_bots", "RECONCILE_SECONDS"]
