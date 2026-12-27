"""Own background tasks, expose failures and await work during application stop."""
import asyncio
import logging
import time
from weakref import WeakKeyDictionary

logger = logging.getLogger(__name__)
KEY = "hst_background_workers"


_delivery_paths = WeakKeyDictionary()


def digital_ready(bot_id):
    """Require both central staging and this bot's sender on the current loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    active = {(task.get_name(), owner) for task, owner in list(_delivery_paths.items())
              if task.get_loop() is loop and not task.done() and not task.cancelling()}
    return (("order-notices", bot_id) in active
            and any(name == "paid-fulfillment" for name, _ in active))


def require_digital_admission(bot_id):
    import database
    if not (database.v52_feature_available("digital")
            and database.v52_feature_available("corefinance") and digital_ready(bot_id)):
        raise ValueError("پذیرش خرید دیجیتال فعلاً آماده نیست. لطفاً بعداً تلاش کنید.")


async def run_in_thread(callback, *args):
    return await finish_on_cancel(asyncio.to_thread(callback, *args))


async def finish_on_cancel(awaitable):
    task = asyncio.create_task(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception as error:
            logger.error("Background work failed during stop: %s", type(error).__name__)
        raise


def start(application, factories, *, restart_limit=3, backoff_seconds=5.0,
          on_failure=None):
    """Start supervised workers (CP0166 SVC-56).

    A crashed worker is restarted with bounded backoff; every crash records
    health state and alarms (log + optional on_failure callback with only the
    worker name and error type). Exhausting the restart budget leaves the
    worker in ``failed`` health so admission/readiness can fail closed.
    Normal completion is not restarted.
    """
    existing = application.bot_data.get(KEY)
    if existing is not None:
        return existing
    state = {"tasks": [], "failures": [], "health": {}}
    application.bot_data[KEY] = state

    async def supervised(name, factory):
        attempts = 0
        while True:
            state["health"][name] = {"status": "running", "restarts": attempts,
                                     "last_error_type": None, "failed_at": None}
            try:
                await factory()
                state["health"][name] = {"status": "complete", "restarts": attempts,
                                         "last_error_type": None, "failed_at": None}
                return
            except asyncio.CancelledError:
                state["health"][name] = {"status": "stopped", "restarts": attempts,
                                         "last_error_type": None, "failed_at": None}
                raise
            except Exception as error:
                attempts += 1
                state["failures"].append((name, type(error).__name__))
                exhausted = attempts > max(0, int(restart_limit))
                state["health"][name] = {
                    "status": "failed" if exhausted else "restarting",
                    "restarts": attempts - 1,
                    "last_error_type": type(error).__name__,
                    "failed_at": int(time.time())}
                logger.error("Background worker %s failed: %s (attempt %s%s)",
                             name, type(error).__name__, attempts,
                             ", restart budget exhausted" if exhausted else "")
                if on_failure is not None:
                    try:
                        on_failure(name, type(error).__name__, state["health"][name])
                    except Exception:
                        logger.error("Worker failure alarm callback failed for %s", name)
                if exhausted:
                    return
                await asyncio.sleep(min(300.0, float(backoff_seconds) * (2 ** (attempts - 1))))

    for name, factory in factories:
        task = asyncio.create_task(supervised(name, factory), name=name)
        state["tasks"].append(task)
        if name in {"paid-fulfillment", "order-notices"}:
            _delivery_paths[task] = getattr(getattr(application, "bot", None), "id", None)
    return state


def health(application):
    """Per-worker health snapshot for readiness/admission gates."""
    state = application.bot_data.get(KEY) if hasattr(application, "bot_data") else None
    if not state:
        return {}
    return {name: dict(info) for name, info in state.get("health", {}).items()}


def workers_ready(application, names=None):
    snapshot = health(application)
    selected = names if names is not None else snapshot.keys()
    return bool(snapshot) and all(
        snapshot.get(name, {}).get("status") in {"running", "complete"}
        for name in selected)


async def stop(application):
    state = application.bot_data.get(KEY)
    if state is None:
        return []
    for task in state["tasks"]:
        _delivery_paths.pop(task, None)
        if not task.done():
            task.cancel()
    await asyncio.gather(*state["tasks"], return_exceptions=True)
    application.bot_data.pop(KEY, None)
    return list(state["failures"])
