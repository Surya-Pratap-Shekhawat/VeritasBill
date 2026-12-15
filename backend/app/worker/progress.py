"""Job progress: persist the stage in PostgreSQL, then broadcast it on Redis Pub/Sub.

The database row is the source of truth (SSE clients read it on connect and on every
keepalive). The Redis message is a low-latency notification on channel `veritas:job:{id}`.
A lost Redis message never loses state; it only delays the client until its next check.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Final, Protocol

from redis.exceptions import RedisError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.forensics import AuditJob, JobStatus
from app.schemas.contracts import JobProgressEvent

logger = logging.getLogger("veritas.progress")

CHANNEL_PREFIX: Final = "veritas:job:"
TERMINAL_STATUSES: Final = frozenset({JobStatus.COMPLETED.value, JobStatus.FAILED.value})

STAGE_PROGRESS: Final[dict[str, int]] = {
    "UPLOADED": 0,
    "QUEUED": 5,
    "OCR_EXTRACTION": 15,
    "STRUCTURED_PARSING": 40,
    "ENTITY_RESOLUTION": 65,
    "FORENSIC_AUDIT": 85,
    "COMPLETED": 100,
    "FAILED": 100,
}


class Publisher(Protocol):
    async def publish(self, channel: str, message: str) -> int: ...


def job_channel(job_id: uuid.UUID | str) -> str:
    return f"{CHANNEL_PREFIX}{job_id}"


def build_event(
    job_id: uuid.UUID,
    status: str,
    stage: str,
    progress: int,
    detail: str = "",
    error_message: str | None = None,
) -> JobProgressEvent:
    return JobProgressEvent(
        job_id=job_id,
        status=status,
        current_stage=stage,
        progress_pct=max(0, min(100, progress)),
        message=detail or None,
        error_message=error_message,
        emitted_at=datetime.now(UTC),
    )


def snapshot_event(job: AuditJob) -> JobProgressEvent:
    """The job's current state as an event (for SSE replay on connect)."""
    return build_event(
        job.id,
        job.status,
        job.current_stage,
        STAGE_PROGRESS.get(job.current_stage, 0),
        error_message=job.error_message,
    )


async def broadcast(redis: Publisher | None, event: JobProgressEvent) -> None:
    if redis is None:
        return
    try:
        await redis.publish(job_channel(event.job_id), event.model_dump_json())
    except (RedisError, OSError) as exc:  # state is already in the DB; clients will catch up
        logger.warning("could not publish progress for job %s: %s", event.job_id, exc)


async def publish_progress(
    redis: Publisher | None,
    db: AsyncSession,
    job_id: uuid.UUID,
    status: str,
    stage: str,
    progress: int,
    detail: str = "",
    error_message: str | None = None,
) -> JobProgressEvent:
    """Persist status/stage/error on the job (own commit), then publish the event."""
    await db.execute(
        update(AuditJob)
        .where(AuditJob.id == job_id)
        .values(status=status, current_stage=stage, error_message=error_message)
    )
    await db.commit()
    event = build_event(job_id, status, stage, progress, detail, error_message)
    await broadcast(redis, event)
    return event
