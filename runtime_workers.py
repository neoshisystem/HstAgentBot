"""Own background tasks, expose failures and await work during application stop."""
import asyncio
import logging
import time
from weakref import WeakKeyDictionary

logger = logging.getLogger(__name__)
KEY = "hst_background_workers"


_delivery_paths = WeakKeyDictionary()


_PERSISTENT_DELIVERY = {"paid-fulfillment", "order-notices"}


def stage_result(stage, *, ok):
    task = asyncio.current_task()
    path = _delivery_paths.get(task)
    if path is not None:
        _, state = path
        state["stages"][stage] = (bool(ok), time.monotonic())
        if task.get_name() in {"account-rotation", "watchdog"}:
            info = state["health"][task.get_name()]
            info.setdefault("checks", {})[stage] = {"ok":bool(ok),"checked_at":int(time.time()),
                                                    "error":None if ok else "processing_failed"}


def _delivery_ready(bot_id, stage):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    from config import WORKER_FULFILLMENT_INTERVAL_SECONDS, WORKER_ORDER_NOTICE_INTERVAL_SECONDS

    available = set()
    for task, (owner, state) in list(_delivery_paths.items()):
        name = task.get_name()
        if (name not in _PERSISTENT_DELIVERY or task.get_loop() is not loop or task.done() or task.cancelling()
                or state["health"].get(name, {}).get("status") != "running"):
            continue
        if state["stage_contract"]:
            stage_name = stage if name == "paid-fulfillment" else f"{stage}-notices"
            ok, observed = state["stages"].get(stage_name, (False, 0))
            interval = (WORKER_FULFILLMENT_INTERVAL_SECONDS if name == "paid-fulfillment"
                        else WORKER_ORDER_NOTICE_INTERVAL_SECONDS)
            if not ok or time.monotonic() - observed > max(120, 3 * interval):
                continue
        if name == "paid-fulfillment" or owner == bot_id:
            available.add(name)
    return _PERSISTENT_DELIVERY <= available


def rotation_ready(bot_id):
    """Fresh central recovery checks plus a sender for this bot on the same loop."""
    from config import WORKER_ROTATION_INTERVAL_SECONDS, WORKER_ORDER_NOTICE_INTERVAL_SECONDS
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    available = set()
    for task, (owner, state) in list(_delivery_paths.items()):
        name = task.get_name()
        if (task.get_loop() is not loop or task.done() or task.cancelling()
                or state["health"].get(name, {}).get("status") != "running"):
            continue
        if name == "account-rotation":
            stages, interval = ("rotation", "compat"), WORKER_ROTATION_INTERVAL_SECONDS
        elif name == "order-notices" and owner == bot_id:
            stages, interval = ("service-notices",), WORKER_ORDER_NOTICE_INTERVAL_SECONDS
        else:
            continue
        checks = [state["stages"].get(stage, (False, 0)) for stage in stages]
        if all(ok and time.monotonic() - checked <= max(120, 3 * interval) for ok, checked in checks):
            available.add(name)
    return available == {"account-rotation", "order-notices"}


def digital_ready(bot_id):
    return _delivery_ready(bot_id, "digital")


def _watchdog_fresh(state):
    from rep_bot import _watchdog_interval
    ok, last = state.get("stages", {}).get("watchdog", (False, 0))
    return ok and 0 <= time.monotonic() - last <= 2 * _watchdog_interval() + 30


def require_watchdog(ctx):
    if not ctx.get("require_service_workers"):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        raise ValueError("دیده‌بان رزرو فعال نیست.") from None
    for task, (_, state) in list(_delivery_paths.items()):
        if (task.get_name() == "watchdog" and task.get_loop() is loop
                and not task.done() and not task.cancelling()
                and state["health"]["watchdog"]["status"] == "running"):
            if _watchdog_fresh(state):
                return
    raise ValueError("دیده‌بان رزرو آماده نیست. پس از بررسی مدیر دوباره اقدام کنید.")


def require_service_admission(ctx, purpose):
    if (ctx.get("require_service_workers") and purpose in {"vpn_buy", "vpn_renew", "vpn_addon"}
            and not _delivery_ready(ctx["bot_id"], "service")):
        raise ValueError("پردازش خرید یا تمدید سرویس فعلاً آماده نیست. بعداً دوباره تلاش کنید.")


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
          on_failure=None, stage_contract=False):
    """Start supervised workers (CP0166 SVC-56).

    A crashed worker is restarted with bounded backoff; every crash records
    health state and alarms (log + optional on_failure callback with only the
    worker name and error type). Exhausting the restart budget leaves the
    worker in ``failed`` health so admission/readiness can fail closed.
    Finite workers may complete; delivery workers must remain running.
    """
    existing = application.bot_data.get(KEY)
    if existing is not None:
        return existing
    state = {"tasks": [], "failures": [], "health": {}, "stages": {}, "stage_contract": stage_contract}
    application.bot_data[KEY] = state

    async def supervised(name, factory):
        attempts = 0
        while True:
            if name == "watchdog":
                state["stages"].pop("watchdog", None)
            if name == "account-rotation":
                for stage in ("rotation", "compat"):
                    state["stages"].pop(stage, None)
            if name == "paid-fulfillment":
                for stage in ("service", "digital"):
                    state["stages"].pop(stage, None)
            if name == "order-notices":
                for stage in ("service-notices", "digital-notices"):
                    state["stages"].pop(stage, None)
            state["health"][name] = {"status": "running", "restarts": attempts,
                                     "last_error_type": None, "failed_at": None}
            try:
                await factory()
                if name in _PERSISTENT_DELIVERY or name in {"account-rotation", "watchdog"}:
                    raise RuntimeError("persistent delivery worker stopped")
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
        if name in {"paid-fulfillment", "order-notices", "account-rotation", "watchdog"}:
            _delivery_paths[task] = (getattr(getattr(application, "bot", None), "id", None), state)
    return state


def health(application):
    """Per-worker health snapshot for readiness/admission gates."""
    state = application.bot_data.get(KEY) if hasattr(application, "bot_data") else None
    if not state:
        return {}
    snapshot = {name: dict(info) for name, info in state.get("health", {}).items()}
    if "watchdog" in snapshot:
        snapshot["watchdog"]["fresh"] = _watchdog_fresh(state)
    return snapshot


def workers_ready(application, names=None):
    snapshot = health(application)
    selected = names if names is not None else snapshot.keys()
    return bool(snapshot) and all(
        snapshot.get(name, {}).get("status") in ({"running"} if name in _PERSISTENT_DELIVERY else {"running", "complete"})
        and (name != "watchdog" or snapshot[name]["fresh"])
        and all(check["ok"] for check in snapshot.get(name, {}).get("checks", {}).values())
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
