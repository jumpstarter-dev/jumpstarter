from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import anyio


async def run_shielded[**P](fn: Callable[P, Awaitable[Any]], *args: P.args, **kwargs: P.kwargs) -> None:
    """Run ``fn(*args, **kwargs)`` to completion even if the caller is cancelled via ``Task.cancel()``.

    gRPC cancels RPC handlers with ``asyncio.Task.cancel()``, which breaks through
    an inline ``anyio.CancelScope(shield=True)``. A child task in a task group is
    untouched by its parent's ``Task.cancel()``, and ``TaskGroup.__aexit__`` waits
    for it to finish before propagating the cancellation.
    """

    async def _run() -> None:
        with anyio.CancelScope(shield=True):
            await fn(*args, **kwargs)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run)
