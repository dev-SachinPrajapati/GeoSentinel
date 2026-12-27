from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from core.config import get_settings
from services.briefings import generate_daily_briefing

logger = logging.getLogger(__name__)


class BriefingScheduler:
    """In-process async daily briefing scheduler (no external queue required).

    Generates today's briefing on startup (idempotent by briefing_date), then
    every day at BRIEFING_HOUR_UTC. With multiple uvicorn workers, the unique
    briefing_date constraint ensures only one briefing is stored per day.
    Disable with BRIEFING_ENABLED=false and drive POST /api/v1/briefings/generate
    from an external cron job instead.
    """

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        if not get_settings().BRIEFING_ENABLED:
            logger.info("BriefingScheduler disabled (BRIEFING_ENABLED=false)")
            return
        self._task = asyncio.create_task(self._run(), name="daily-briefing-scheduler")
        logger.info("BriefingScheduler started")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("BriefingScheduler stopped")

    @staticmethod
    def seconds_until_next_run(now: datetime | None = None) -> float:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        hour = max(0, min(23, int(get_settings().BRIEFING_HOUR_UTC)))
        next_run = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        return (next_run - now).total_seconds()

    async def _run(self) -> None:
        while True:
            try:
                await generate_daily_briefing()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("briefing.scheduler generation failed")
                await asyncio.sleep(60)
                continue
            delay = self.seconds_until_next_run()
            logger.info("briefing.scheduler next_run_in_seconds=%.0f", delay)
            await asyncio.sleep(delay)


briefing_scheduler = BriefingScheduler()
