"""Bounded thread pools that keep blocking calls from delaying each other.

``asyncio.to_thread`` shares one pool of ``min(32, CPUs + 4)`` threads, so a few
hanging datasheet calls stopped every chat and left uploaded files undeleted.
Each kind of work gets its own pool here. Conversation logs stay on the asyncio
default pool, which nothing else in the request path uses.

Threads start on demand. The pools are deliberately not closed in an application
shutdown hook: Mangum runs that hook after every Lambda request, and requests
cancelled at shutdown still have files to delete. The interpreter joins the
threads at exit, as it does for the default pool.
"""

import asyncio
import contextvars
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from functools import lru_cache, partial
from typing import Any

from backend.app.config import settings


class BlockingPool(Enum):
    """Kinds of blocking work that must not wait for each other."""

    CHAT = "chat"
    DATASHEET = "datasheet"
    CLEANUP = "cleanup"


@lru_cache(maxsize=None)
def get_executor(pool: BlockingPool) -> ThreadPoolExecutor:
    """Return the executor of a pool, created on first use.

    Args:
        pool: The kind of work the executor runs.

    Returns:
        The process-wide executor, sized from settings.
    """
    max_workers = {
        BlockingPool.CHAT: settings.chat_max_threads,
        BlockingPool.DATASHEET: settings.datasheet_max_threads,
        BlockingPool.CLEANUP: settings.cleanup_max_threads,
    }[pool]
    return ThreadPoolExecutor(max_workers, thread_name_prefix=pool.value)


async def run_blocking(
    pool: BlockingPool, function: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    """Run a blocking function in a pool, like ``asyncio.to_thread``.

    Context variables reach the thread. Cancelling the caller drops the call if
    it is still queued; a call that already started runs until it returns.

    Args:
        pool: The pool whose threads run the function.
        function: The blocking function.
        *args: Positional arguments for the function.
        **kwargs: Keyword arguments for the function.

    Returns:
        Whatever the function returns.
    """
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        get_executor(pool), partial(context.run, function, *args, **kwargs)
    )
