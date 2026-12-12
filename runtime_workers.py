"""Own background tasks, expose failures and await work during application stop."""
import asyncio
import logging

logger = logging.getLogger(__name__)
KEY = "hst_background_workers"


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
    return state


async def stop(application):
    state = application.bot_data.get(KEY)
    if state is None:
        return []
    for task in state["tasks"]:
        if not task.done():
            task.cancel()
    await asyncio.gather(*state["tasks"], return_exceptions=True)
    application.bot_data.pop(KEY, None)
    return list(state["failures"])
