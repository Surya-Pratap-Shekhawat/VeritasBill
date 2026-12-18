"""`/api/v1/jobs`: upload, samples, history, report, live progress (SSE), pages, files, dispute.

Uploads return immediately (202 + job_id). OCR and analysis run in the ARQ worker; clients
follow progress on `GET /{job_id}/events` and fetch the report when it completes.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
import unicodedata
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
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
from fastapi import Path as PathParam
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
RETRY_STALE_AFTER: Final = timedelta(minutes=5)
MAX_PAGE_NUMBER: Final = 10_000
STORED_NAME_MAX: Final = 120
DISPLAY_NAME_MAX: Final = 255
_UNSAFE_FILENAME_CHARS: Final = re.compile(r"[^A-Za-z0-9._-]+")
_DISPLAY_UNSAFE_CHARS: Final = re.compile(
    r'[\x00-\x1f\x7f-\x9f"<>|*?:\\/\u200b-\u200f\u2028\u2029\ufeff]'
)
QUEUE_UNAVAILABLE: Final = "The background job queue is unavailable. Please try again shortly."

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


def _basename(name: str | None) -> str:
    """The last path component under both POSIX and Windows rules ("..\\..\\x.pdf" -> x.pdf)."""
    raw = (name or "").replace("\x00", "")
    return PureWindowsPath(PurePosixPath(raw).name).name


def safe_filename(name: str | None) -> str:
    """An ASCII-only name for the stored file: no traversal, quotes or control characters,
    at most 120 characters, keeping a short extension."""
    base = unicodedata.normalize("NFKD", _basename(name))
    base = base.encode("ascii", "ignore").decode("ascii")
    stem, dot, suffix = base.rpartition(".")
    if not dot or not re.fullmatch(r"[A-Za-z0-9]{1,8}", suffix):
        stem, suffix = base, ""
    stem = _UNSAFE_FILENAME_CHARS.sub("_", stem).strip("._") or "document"
    suffix = suffix.lower()
    keep = STORED_NAME_MAX - (len(suffix) + 1 if suffix else 0)
    return f"{stem[:keep].rstrip('._') or 'document'}{'.' + suffix if suffix else ''}"


def display_filename(name: str | None, fallback: str = "document") -> str:
    """The user's file name for display and Content-Disposition: Unicode kept, path parts,
    quotes and control characters removed, at most 255 characters keeping the extension."""
    base = unicodedata.normalize("NFC", _basename(name))
    base = re.sub(r"\s+", " ", _DISPLAY_UNSAFE_CHARS.sub("", base)).strip(" .")
    if not base:
        return fallback
    if len(base) > DISPLAY_NAME_MAX:
        stem, dot, suffix = base.rpartition(".")
        if dot and 0 < len(suffix) <= 8:
            base = f"{stem[: DISPLAY_NAME_MAX - len(suffix) - 1]}.{suffix}"
        else:
            base = base[:DISPLAY_NAME_MAX]
    return base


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


async def _enqueue_or_fail(
    db: AsyncSession, queue: JobQueue, job: AuditJob, *, attempt: str | None = None
) -> None:
    """Queue `process_audit_job`; if Redis refuses, record the job as FAILED and answer 503.

    ARQ ignores a job id it has already seen (its result is kept for a while), so a retry
    passes a fresh `attempt` suffix to be queued again.
    """
    arq_id = f"audit:{job.id}" if attempt is None else f"audit:{job.id}:retry:{attempt}"
    try:
        await queue.enqueue_job("process_audit_job", str(job.id), _job_id=arq_id)
    except (RedisError, OSError) as exc:
        logger.exception("could not enqueue job %s", job.id)
        job.status, job.current_stage = JobStatus.FAILED.value, "FAILED"
        job.error_message = QUEUE_UNAVAILABLE
        await db.commit()
        raise HTTPException(status_code=503, detail=QUEUE_UNAVAILABLE) from exc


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
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")
        if sniff_mime(head) is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Unsupported file type. Please upload a PDF, PNG, JPEG or WEBP copy of "
                    "the bill."
                ),
            )
        try:
            await asyncio.to_thread(inspect_document, incoming)
        except DocumentError as exc:
            shown = display_filename(file.filename)
            raise HTTPException(
                status_code=400, detail=str(exc).replace(incoming.name, shown)
            ) from exc
        currency_code = currency.upper()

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
                    AuditJob.currency == currency_code,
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
            filename=display_filename(file.filename, final_path.name),
            file_path=str(final_path),
            currency=currency_code,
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


@router.post(
    "/{job_id}/retry",
    response_model=JobUploadResponse,
    status_code=202,
    responses={
        404: {"description": "no such job"},
        409: {"description": "the job completed, or is still running"},
        410: {"description": "the stored document is gone; upload it again"},
        503: {"description": "job queue unavailable"},
    },
)
async def retry_job(
    job_id: uuid.UUID,
    db: DbSession,
    queue: Annotated[JobQueue, Depends(get_job_queue)],
) -> JobUploadResponse:
    """Re-run a FAILED job, or one stuck QUEUED/PROCESSING for over 5 minutes (a worker
    that died or was never started), from the stored document."""
    job = await _get_job_or_404(db, job_id)
    if job.status == JobStatus.COMPLETED.value:
        raise HTTPException(
            status_code=409,
            detail="This audit already completed. Upload the bill again to run a new audit.",
        )
    if job.status in (JobStatus.QUEUED.value, JobStatus.PROCESSING.value):
        updated = job.updated_at
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        if datetime.now(UTC) - updated < RETRY_STALE_AFTER:
            raise HTTPException(
                status_code=409,
                detail="This audit is still running. Please wait for it to finish.",
            )
    if not Path(job.file_path).is_file():
        raise HTTPException(
            status_code=410,
            detail="The original document is no longer stored. Please upload it again.",
        )
    job.status, job.current_stage, job.error_message = JobStatus.QUEUED.value, "QUEUED", None
    await db.commit()
    await _enqueue_or_fail(db, queue, job, attempt=uuid.uuid4().hex[:12])
    return JobUploadResponse(
        job_id=job.id,
        status=JobStatus.QUEUED,
        cached=False,
        file_sha256=job.file_sha256,
        filename=job.filename,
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
        # Runs on normal exit, client disconnect and cancellation alike. Each step is
        # independent, so a failed unsubscribe never leaks the connection.
        with contextlib.suppress(Exception):
            await pubsub.unsubscribe()
        with contextlib.suppress(Exception):
            await pubsub.aclose()
        with contextlib.suppress(Exception):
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
async def get_page_image(
    job_id: uuid.UUID,
    page_number: Annotated[int, PathParam(ge=1, le=MAX_PAGE_NUMBER)],
    db: DbSession,
) -> Response:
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
    # Only ever delete inside the upload folder, whatever the stored path says.
    try:
        target = path.resolve()
        if target.is_relative_to(upload_dir().resolve()) and target.is_file():
            target.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError):
        logger.warning("could not remove the stored document of job %s", job_id)
    return Response(status_code=204)
