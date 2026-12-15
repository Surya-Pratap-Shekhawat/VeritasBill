"""`/api/v1/jobs`: upload, samples, history, report, live progress (SSE), pages, files, dispute.

Uploads return immediately (202 + job_id). OCR and analysis run in the ARQ worker; clients
follow progress on `GET /{job_id}/events` and fetch the report when it completes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, Final, Protocol

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, StreamingResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import delete, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.models.forensics import AuditJob, ExtractedLineItem, JobStatus
from app.schemas.contracts import (
    AuditReportResponse,
    DisputeLetterResponse,
    JobProgressEvent,
    JobSummary,
    JobUploadResponse,
)
from app.services.dispute_generator import build_dispute_letter, build_dispute_letter_polished
from app.services.ocr_pipeline import (
    MAGIC_SNIFF_BYTES,
    DocumentError,
    detect_mime,
    inspect_document,
    render_page_png,
    sniff_mime,
)
from app.services.report_builder import build_report, document_info
from app.services.sample_generator import SamplePreset, get_sample, render_bill_pdf
from app.worker.progress import TERMINAL_STATUSES, job_channel, snapshot_event

logger = logging.getLogger("veritas.api")

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

UPLOAD_CHUNK_BYTES: Final = 1024 * 1024
RECENT_JOBS_LIMIT: Final = 25
SSE_KEEPALIVE_SECONDS: Final = 15.0
SSE_POLL_SECONDS: Final = 1.0
ACTIVE_OR_DONE: Final = (
    JobStatus.QUEUED.value,
    JobStatus.PROCESSING.value,
    JobStatus.COMPLETED.value,
)
_UNSAFE_FILENAME_CHARS: Final = re.compile(r"[^A-Za-z0-9._-]+")

DbSession = Annotated[AsyncSession, Depends(get_db)]


class JobQueue(Protocol):
    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any: ...


def get_job_queue(request: Request) -> JobQueue:
    pool = getattr(request.app.state, "arq_pool", None)
    if pool is None:
        raise HTTPException(status_code=503, detail="job queue is not available")
    return pool


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def upload_dir() -> Path:
    path = Path(settings.UPLOAD_DIR).resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_filename(name: str | None) -> str:
    base = Path(name or "document").name
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", base).strip("._") or "document"
    return cleaned[-120:]


async def _get_job_or_404(db: AsyncSession, job_id: uuid.UUID) -> AuditJob:
    job = await db.get(AuditJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    return job


def _sse(event: JobProgressEvent) -> str:
    return f"data: {event.model_dump_json()}\n\n"


async def _save_upload(file: UploadFile, destination: Path) -> tuple[str, int, bytes]:
    """Stream the upload to `destination`. Returns (sha256, size, head bytes)."""
    limit = settings.max_upload_bytes
    hasher = hashlib.sha256()
    size = 0
    head = b""
    with destination.open("wb") as out:
        while chunk := await file.read(UPLOAD_CHUNK_BYTES):
            size += len(chunk)
            if size > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"file exceeds the {settings.MAX_UPLOAD_MB} MB upload limit",
                )
            if len(head) < MAGIC_SNIFF_BYTES:
                head += chunk[: MAGIC_SNIFF_BYTES - len(head)]
            hasher.update(chunk)
            out.write(chunk)
    return hasher.hexdigest(), size, head


async def _enqueue_or_fail(db: AsyncSession, queue: JobQueue, job: AuditJob) -> None:
    """Queue `process_audit_job`; if Redis refuses, record the job as FAILED and answer 503."""
    try:
        await queue.enqueue_job("process_audit_job", str(job.id), _job_id=f"audit:{job.id}")
    except (RedisError, OSError) as exc:
        logger.exception("could not enqueue job %s", job.id)
        job.status, job.current_stage = JobStatus.FAILED.value, "FAILED"
        job.error_message = f"could not enqueue the job: {exc}"[:1000]
        await db.commit()
        raise HTTPException(status_code=503, detail="job queue is unavailable") from exc


async def _load_report(db: AsyncSession, job_id: uuid.UUID) -> AuditReportResponse:
    job = await db.scalar(
        select(AuditJob)
        .where(AuditJob.id == job_id)
        .options(
            selectinload(AuditJob.line_items).selectinload(ExtractedLineItem.matched_reference),
            selectinload(AuditJob.findings),
        )
    )
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    info = await asyncio.to_thread(document_info, job.file_path)
    return build_report(job, info)


# --------------------------------------------------------------------------------------
# Upload
# --------------------------------------------------------------------------------------


@router.post(
    "/upload",
    response_model=JobUploadResponse,
    status_code=202,
    responses={
        200: {"model": JobUploadResponse, "description": "identical upload reused (cached)"},
        400: {"description": "not a valid PDF/PNG/JPEG/WEBP document"},
        413: {"description": "file larger than MAX_UPLOAD_MB"},
    },
)
async def upload_job(
    response: Response,
    db: DbSession,
    queue: Annotated[JobQueue, Depends(get_job_queue)],
    file: Annotated[UploadFile, File(description="Itemized bill: PDF, PNG, JPEG or WEBP")],
    admission_days: Annotated[int | None, Form(ge=1, le=365)] = None,
    currency: Annotated[str, Form(pattern=r"^[A-Za-z]{3}$")] = "INR",
    force: Annotated[bool, Form()] = False,
) -> JobUploadResponse:
    directory = upload_dir()
    incoming = directory / f".incoming-{uuid.uuid4().hex}"
    try:
        try:
            sha256, size, head = await _save_upload(file, incoming)
        finally:
            await file.close()
        if size == 0:
            raise HTTPException(status_code=400, detail="the uploaded file is empty")
        if sniff_mime(head) is None:
            raise HTTPException(
                status_code=400,
                detail="unsupported or invalid file: expected a PDF, PNG, JPEG or WEBP document",
            )
        try:
            await asyncio.to_thread(inspect_document, incoming)
        except DocumentError as exc:
            shown = safe_filename(file.filename)
            raise HTTPException(
                status_code=400, detail=str(exc).replace(incoming.name, shown)
            ) from exc

        if not force:
            # After processing, `admission_days` holds the effective stay (the caller's value,
            # or the one printed on the bill). An explicit value must match it; an upload
            # without one reuses the latest audit of the same bytes.
            same_stay = (
                AuditJob.admission_days == admission_days
                if admission_days is not None
                else true()
            )
            existing = await db.scalar(
                select(AuditJob)
                .where(
                    AuditJob.file_sha256 == sha256,
                    same_stay,
                    AuditJob.status.in_(ACTIVE_OR_DONE),
                )
                .order_by(AuditJob.created_at.desc())
                .limit(1)
            )
            if existing is not None:
                response.status_code = 200
                return JobUploadResponse(
                    job_id=existing.id,
                    status=existing.status,
                    cached=True,
                    file_sha256=sha256,
                    filename=existing.filename,
                )

        job_id = uuid.uuid4()
        final_path = directory / f"{job_id}_{safe_filename(file.filename)}"
        incoming.replace(final_path)
        job = AuditJob(
            id=job_id,
            file_sha256=sha256,
            filename=(file.filename or final_path.name)[:255],
            file_path=str(final_path),
            currency=currency.upper(),
            admission_days=admission_days,
            status=JobStatus.QUEUED.value,
            current_stage="QUEUED",
        )
        db.add(job)
        await db.commit()
    finally:
        incoming.unlink(missing_ok=True)

    await _enqueue_or_fail(db, queue, job)
    return JobUploadResponse(
        job_id=job_id,
        status=JobStatus.QUEUED,
        cached=False,
        file_sha256=sha256,
        filename=job.filename,
    )


# --------------------------------------------------------------------------------------
# Live sample cases
# --------------------------------------------------------------------------------------


@router.post(
    "/samples/{preset}",
    response_model=JobUploadResponse,
    status_code=202,
    responses={503: {"description": "job queue unavailable"}},
)
async def create_sample_job(
    preset: SamplePreset,
    db: DbSession,
    queue: Annotated[JobQueue, Depends(get_job_queue)],
) -> JobUploadResponse:
    """Render a synthetic bill with known violations and audit it through the real worker."""
    spec = get_sample(preset)
    pdf = await asyncio.to_thread(render_bill_pdf, spec)
    job_id = uuid.uuid4()
    path = upload_dir() / f"{job_id}_{safe_filename(spec.filename)}"
    await asyncio.to_thread(path.write_bytes, pdf)

    job = AuditJob(
        id=job_id,
        file_sha256=hashlib.sha256(pdf).hexdigest(),
        filename=spec.filename,
        file_path=str(path),
        currency="INR",
        admission_days=spec.admission_days,
        status=JobStatus.QUEUED.value,
        current_stage="QUEUED",
    )
    db.add(job)
    try:
        await db.commit()
    except Exception:
        path.unlink(missing_ok=True)
        raise
    await _enqueue_or_fail(db, queue, job)
    return JobUploadResponse(
        job_id=job_id,
        status=JobStatus.QUEUED,
        cached=False,
        file_sha256=job.file_sha256,
        filename=job.filename,
    )


# --------------------------------------------------------------------------------------
# History and report
# --------------------------------------------------------------------------------------


@router.get("", response_model=list[JobSummary])
async def list_jobs(db: DbSession) -> list[JobSummary]:
    jobs = await db.scalars(
        select(AuditJob).order_by(AuditJob.created_at.desc()).limit(RECENT_JOBS_LIMIT)
    )
    return [JobSummary.model_validate(job) for job in jobs]


@router.get("/{job_id}", response_model=AuditReportResponse)
async def get_report(job_id: uuid.UUID, db: DbSession) -> AuditReportResponse:
    return await _load_report(db, job_id)


@router.get(
    "/{job_id}/dispute-letter",
    response_model=DisputeLetterResponse,
    responses={400: {"description": "the audit has not completed"}},
)
async def get_dispute_letter(
    job_id: uuid.UUID,
    db: DbSession,
    polish: Annotated[
        bool,
        Query(description="Let Claude reword the summary paragraph (numbers are verified)."),
    ] = False,
) -> DisputeLetterResponse:
    report = await _load_report(db, job_id)
    if report.status is not JobStatus.COMPLETED:
        raise HTTPException(
            status_code=400,
            detail=(
                f"job {job_id} is {report.status.value}; "
                "a dispute letter needs a completed audit"
            ),
        )
    if polish:
        letter, source = await build_dispute_letter_polished(report)
    else:
        letter, source = build_dispute_letter(report), "deterministic"
    return DisputeLetterResponse(
        job_id=report.job_id, currency=report.currency, summary_source=source, **letter
    )


# --------------------------------------------------------------------------------------
# Live progress (Server-Sent Events)
# --------------------------------------------------------------------------------------


async def _load_snapshot(job_id: uuid.UUID) -> JobProgressEvent | None:
    async with AsyncSessionLocal() as db:
        job = await db.get(AuditJob, job_id)
        return snapshot_event(job) if job is not None else None


async def _event_stream(request: Request, job_id: uuid.UUID) -> AsyncIterator[str]:
    snapshot = await _load_snapshot(job_id)
    if snapshot is None:
        return
    if snapshot.status.value in TERMINAL_STATUSES:
        yield _sse(snapshot)
        return

    redis = Redis.from_url(settings.REDIS_URL)
    pubsub = redis.pubsub()
    try:
        await pubsub.subscribe(job_channel(job_id))
        # Re-read after subscribing: a terminal event published between the first read and
        # the subscription would otherwise be missed.
        snapshot = await _load_snapshot(job_id)
        if snapshot is None:
            return
        yield _sse(snapshot)
        if snapshot.status.value in TERMINAL_STATUSES:
            return

        last_sent = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=SSE_POLL_SECONDS
            )
            if message is not None and message.get("type") == "message":
                raw = message["data"]
                payload = raw.decode() if isinstance(raw, bytes) else str(raw)
                try:
                    event = JobProgressEvent.model_validate(json.loads(payload))
                except ValueError:
                    logger.warning("ignoring malformed progress message on job %s", job_id)
                    continue
                yield _sse(event)
                last_sent = time.monotonic()
                if event.status.value in TERMINAL_STATUSES:
                    return
            elif time.monotonic() - last_sent >= SSE_KEEPALIVE_SECONDS:
                # The DB is the source of truth: catch a terminal state whose Redis
                # message was lost, then keep the connection alive.
                snapshot = await _load_snapshot(job_id)
                if snapshot is None:
                    return
                if snapshot.status.value in TERMINAL_STATUSES:
                    yield _sse(snapshot)
                    return
                yield ": keepalive\n\n"
                last_sent = time.monotonic()
    finally:
        try:
            await pubsub.unsubscribe()
            await pubsub.aclose()
        finally:
            await redis.aclose()


@router.get("/{job_id}/events", response_class=StreamingResponse)
async def stream_events(job_id: uuid.UUID, request: Request, db: DbSession) -> StreamingResponse:
    await _get_job_or_404(db, job_id)
    await db.close()  # do not hold a connection for the life of the stream
    return StreamingResponse(
        _event_stream(request, job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------------------------
# Document access
# --------------------------------------------------------------------------------------


@router.get(
    "/{job_id}/pages/{page_number}",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def get_page_image(job_id: uuid.UUID, page_number: int, db: DbSession) -> Response:
    job = await _get_job_or_404(db, job_id)
    if not Path(job.file_path).is_file():
        raise HTTPException(status_code=404, detail="the stored document is missing")
    try:
        png = await asyncio.to_thread(render_page_png, job.file_path, page_number)
    except DocumentError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"}
    )


@router.get("/{job_id}/file", response_class=FileResponse)
async def get_original_file(job_id: uuid.UUID, db: DbSession) -> FileResponse:
    job = await _get_job_or_404(db, job_id)
    path = Path(job.file_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="the stored document is missing")
    try:
        media_type = detect_mime(path)
    except DocumentError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        path, media_type=media_type, filename=job.filename, content_disposition_type="inline"
    )


@router.delete("/{job_id}", status_code=204, response_class=Response)
async def delete_job(job_id: uuid.UUID, db: DbSession) -> Response:
    job = await _get_job_or_404(db, job_id)
    path = Path(job.file_path)
    await db.execute(delete(AuditJob).where(AuditJob.id == job_id))  # FKs cascade
    await db.commit()
    upload_root = upload_dir()
    if path.is_file() and path.resolve().is_relative_to(upload_root):
        path.unlink(missing_ok=True)
    return Response(status_code=204)
