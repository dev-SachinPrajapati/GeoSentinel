from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

TaskFn = Callable[[], Awaitable[None]]


class BackgroundTaskQueue:
    """Tiny in-process async task queue.

    Used for post-commit AI work so ingestion/request paths are not blocked.
    Tasks must handle their own errors.
    """

    def __init__(self, *, maxsize: int = 200, workers: int = 1) -> None:
        self._queue: asyncio.Queue[TaskFn | None] = asyncio.Queue(maxsize=maxsize)
        self._workers_n = workers
        self._workers: list[asyncio.Task[None]] = []
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        for i in range(self._workers_n):
            self._workers.append(asyncio.create_task(self._run(i), name=f"event-task-{i}"))
        logger.info("BackgroundTaskQueue started workers=%s", self._workers_n)

    async def stop(self) -> None:
        if not self._started:
            return
        for _ in self._workers:
            await self._queue.put(None)
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._started = False
        logger.info("BackgroundTaskQueue stopped")

    def submit(self, fn: TaskFn) -> None:
        """Best-effort enqueue; never raises into ingestion/request path."""
        if not self._started:
            logger.warning("BackgroundTaskQueue not started; dropping task")
            return
        try:
            self._queue.put_nowait(fn)
        except asyncio.QueueFull:
            logger.warning("BackgroundTaskQueue full; dropping task")

    async def _run(self, worker_id: int) -> None:
        while True:
            fn = await self._queue.get()
            try:
                if fn is None:
                    return
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background task failed worker=%s", worker_id)
            finally:
                self._queue.task_done()


event_task_queue = BackgroundTaskQueue()
