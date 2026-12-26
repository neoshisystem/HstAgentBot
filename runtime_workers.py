"""Own background tasks, expose failures and await work during application stop."""
import asyncio
import logging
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


def start(application, factories):
    existing = application.bot_data.get(KEY)
    if existing is not None:
        return existing
    state = {"tasks": [], "failures": []}
    application.bot_data[KEY] = state

    def finished(task):
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                state["failures"].append((task.get_name(), type(error).__name__))
                logger.error("Background worker %s failed: %s", task.get_name(), type(error).__name__)

    for name, factory in factories:
        task = asyncio.create_task(factory(), name=name)
        task.add_done_callback(finished)
        state["tasks"].append(task)
        if name in {"paid-fulfillment", "order-notices"}:
            _delivery_paths[task] = getattr(getattr(application, "bot", None), "id", None)
    return state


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
