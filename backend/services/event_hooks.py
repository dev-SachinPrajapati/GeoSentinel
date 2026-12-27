from __future__ import annotations

import logging
from uuid import UUID

from services.event_tasks import event_task_queue

logger = logging.getLogger(__name__)


def enqueue_event_ai_tasks(event_id: UUID) -> None:
    """Queue post-commit AI work for a newly created event.

    Never blocks ingestion or request handling; both tasks swallow their own
    errors and fall back deterministically.
    """
    from services.subscriptions import match_subscriptions_for_event
    from services.summaries import generate_event_summary

    event_task_queue.submit(lambda: generate_event_summary(event_id))
    event_task_queue.submit(lambda: match_subscriptions_for_event(event_id))
