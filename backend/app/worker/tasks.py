"""ARQ worker: OCR -> structured extraction -> entity resolution -> forensic audit -> persist.

Start a worker (from backend/):

    arq app.worker.tasks.WorkerSettings

`process_audit_job` is idempotent: a retry deletes the job's previous line items and
findings in the same transaction that writes the new ones.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import uuid
from collections.abc import Callable
from typing import Any, Final

from arq.connections import RedisSettings
from pydantic import ValidationError
from sqlalchemy import delete, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.forensics.engine import ForensicsEngine
from app.models.forensics import AuditFinding, AuditJob, ExtractedLineItem, JobStatus
from app.schemas.contracts import (
    DocumentExtractionResult,
    ForensicAuditResult,
    ResolvedLineItem,
    sanitize_text,
)
from app.services.embeddings import get_embedding_service
from app.services.entity_resolver import EntityResolver
from app.services.llm_extractor import ExtractionError, describe_mode, extract_structured_bill
from app.services.ocr_pipeline import (
    MAX_PAGES,
    NO_TEXT_MESSAGE,
    DocumentError,
    extract_document_blocks,
)
from app.worker.progress import publish_progress

logger = logging.getLogger("veritas.worker")

ERROR_MESSAGE_MAX: Final = 1000
VENDOR_NAME_MAX: Final = 255  # AuditJob.vendor_name
INVOICE_NUMBER_MAX: Final = 128  # AuditJob.invoice_number
CITATION_MAX: Final = 255  # AuditFinding.citation
EXPLANATION_MAX: Final = 4000
PROCESSING: Final = JobStatus.PROCESSING.value
COMPLETED: Final = JobStatus.COMPLETED.value
FAILED: Final = JobStatus.FAILED.value


_PYDANTIC_URL_RE: Final = re.compile(r"\s*For further information visit https?://\S+", re.I)
_URL_RE: Final = re.compile(r"https?://\S+")
_GENERIC_FAILURE: Final = "An unexpected error interrupted the audit. Please try again."


def user_error_message(exc: BaseException) -> str:
    """A short, plain-English failure message for the job record and the UI.

    Only our own user-facing errors (`ExtractionError`, `DocumentError`) pass their text
    through; anything else maps to a fixed sentence. Tracebacks, SQL and validator URLs never
    reach the client: the full traceback is logged by the caller.
    """
    if isinstance(exc, ExtractionError | DocumentError):
        text = _URL_RE.sub("", _PYDANTIC_URL_RE.sub("", str(exc)))
        text = sanitize_text(text, ERROR_MESSAGE_MAX)
        return text or _GENERIC_FAILURE
    if isinstance(exc, ValidationError):
        return (
            "The line items on this bill could not be read reliably. Please upload a clearer "
            "copy of the itemized bill."
        )
    if isinstance(exc, FileNotFoundError):
        return "The uploaded file is no longer available. Please upload it again."
    if isinstance(exc, TimeoutError | asyncio.CancelledError):
        return "The audit took too long and was stopped. Please try again."
    if isinstance(exc, SQLAlchemyError):
        return "A database error interrupted the audit. Please try again."
    if isinstance(exc, MemoryError):
        return "This document is too large to process. Please upload a smaller file."
    return _GENERIC_FAILURE


async def _record_failure(
    redis: Any,
    session_factory: Callable[[], AsyncSession],
    job_id: uuid.UUID,
    message: str,
) -> None:
    """Mark the job FAILED from a fresh session (the failing one may be unusable)."""
    try:
        async with session_factory() as fresh:
            await publish_progress(
                redis, fresh, job_id, FAILED, "FAILED", 100, "Audit failed", error_message=message
            )
    except Exception:
        logger.exception("could not record failure of job %s", job_id)


async def process_audit_job(ctx: dict[str, Any], job_id_str: str) -> dict[str, Any]:
    """Run the full audit pipeline for one job. Never raises: failures are persisted."""
    try:
        job_id = uuid.UUID(job_id_str)
    except (TypeError, ValueError):
        logger.error("ignoring audit task with an invalid job id %r", job_id_str)
        return {"job_id": str(job_id_str), "status": "INVALID"}
    redis = ctx.get("redis")
    session_factory: Callable[[], AsyncSession] = ctx.get("session_factory", AsyncSessionLocal)
    resolver: EntityResolver = ctx.get("resolver") or EntityResolver()
    forensics: ForensicsEngine = ctx.get("forensics") or ForensicsEngine()

    async with session_factory() as db:
        job = await db.get(AuditJob, job_id)
        if job is None:
            logger.warning("job %s no longer exists (deleted before processing)", job_id)
            return {"job_id": job_id_str, "status": "MISSING"}
        file_path, currency, user_admission_days = job.file_path, job.currency, job.admission_days

        try:
            await publish_progress(
                redis, db, job_id, PROCESSING, "OCR_EXTRACTION", 15, "Reading the document"
            )
            total_pages, blocks = await asyncio.to_thread(extract_document_blocks, file_path)
            if not blocks:
                raise ExtractionError(NO_TEXT_MESSAGE)

            read_pages = min(total_pages, MAX_PAGES)
            pages_note = (
                f"read the first {MAX_PAGES} of {total_pages} pages"
                if total_pages > MAX_PAGES
                else f"{read_pages} page(s)"
            )
            await publish_progress(
                redis, db, job_id, PROCESSING, "STRUCTURED_PARSING", 40,
                f"{len(blocks)} text regions, {pages_note}; parsing with {describe_mode()}",
            )
            extraction = await extract_structured_bill(blocks)

            await publish_progress(
                redis, db, job_id, PROCESSING, "ENTITY_RESOLUTION", 65,
                f"Matching {len(extraction.items)} line items to the reference catalogue",
            )
            resolved = await resolver.resolve_batch(db, extraction.items)

            await publish_progress(
                redis, db, job_id, PROCESSING, "FORENSIC_AUDIT", 85,
                "Running deterministic forensic rules",
            )
            admission_days = (
                user_admission_days
                if user_admission_days is not None
                else extraction.admission_days
            )
            result = forensics.audit(
                resolved,
                extraction.stated_grand_total,
                admission_days,
                currency,
                invoice_date=extraction.invoice_date,
            )

            await persist_audit(db, job_id, extraction, resolved, result, admission_days)
            completed_note = f"{len(result.findings)} finding(s); overcharge {currency} " + (
                f"{result.total_overcharge:,.2f}"
            )
            if total_pages > MAX_PAGES:
                completed_note += f"; only the first {MAX_PAGES} of {total_pages} pages were read"
            await publish_progress(
                redis, db, job_id, COMPLETED, "COMPLETED", 100, completed_note
            )
            return {
                "job_id": job_id_str,
                "status": COMPLETED,
                "findings": len(result.findings),
                "total_overcharge": str(result.total_overcharge),
            }
        except asyncio.CancelledError as exc:  # ARQ job timeout or worker shutdown
            logger.warning("audit job %s was cancelled", job_id)
            await _safe_rollback(db)
            await _record_failure(redis, session_factory, job_id, user_error_message(exc))
            raise
        except Exception as exc:
            logger.exception("audit job %s failed", job_id)
            message = user_error_message(exc)
            await _safe_rollback(db)
            await _record_failure(redis, session_factory, job_id, message)
            return {"job_id": job_id_str, "status": FAILED, "error": message}


async def _safe_rollback(db: AsyncSession) -> None:
    try:
        await db.rollback()
    except Exception:
        logger.exception("rollback failed")


async def persist_audit(
    db: AsyncSession,
    job_id: uuid.UUID,
    extraction: DocumentExtractionResult,
    resolved: list[ResolvedLineItem],
    result: ForensicAuditResult,
    admission_days: int | None,
) -> None:
    """Replace the job's line items and findings and set its totals, in one transaction."""
    await db.execute(delete(AuditFinding).where(AuditFinding.job_id == job_id))
    await db.execute(delete(ExtractedLineItem).where(ExtractedLineItem.job_id == job_id))

    line_ids: dict[tuple[int, int], uuid.UUID] = {}
    rows: list[ExtractedLineItem] = []
    for item in resolved:
        row_id = uuid.uuid4()
        line_ids[(item.page_number, item.line_number)] = row_id
        rows.append(
            ExtractedLineItem(
                id=row_id,
                job_id=job_id,
                line_number=item.line_number,
                page_number=item.page_number,
                raw_description=item.raw_description[:2000],
                quantity=item.quantity,
                unit_price=item.unit_price,
                tax_rate_applied=item.tax_rate_applied,
                tax_amount=item.tax_amount,
                line_total=item.line_total,
                bbox=item.bbox.model_dump() if item.bbox is not None else None,
                matched_reference_id=item.matched_reference_id,
                match_confidence=item.match_confidence,
                match_method=item.match_method.value if item.match_method else None,
            )
        )
    db.add_all(rows)
    await db.flush()

    db.add_all(
        AuditFinding(
            job_id=job_id,
            line_item_id=(
                line_ids.get((finding.page_number or 1, finding.line_number))
                if finding.line_number is not None
                else None
            ),
            rule_code=finding.rule_code.value,
            severity=finding.severity.value,
            billed_amount=finding.billed_amount,
            fair_amount=finding.fair_amount,
            overcharge_delta=finding.overcharge_delta,
            explanation=finding.explanation[:EXPLANATION_MAX],
            citation=sanitize_text(finding.citation, CITATION_MAX),
        )
        for finding in result.findings
    )

    await db.execute(
        update(AuditJob)
        .where(AuditJob.id == job_id)
        .values(
            vendor_name=sanitize_text(extraction.vendor_name, VENDOR_NAME_MAX),
            invoice_number=sanitize_text(extraction.invoice_number, INVOICE_NUMBER_MAX),
            invoice_date=extraction.invoice_date,
            admission_days=admission_days,
            stated_grand_total=extraction.stated_grand_total,
            total_billed=result.total_billed,
            total_verified_fair=result.total_verified_fair,
            total_overcharge=result.total_overcharge,
            status=COMPLETED,
            current_stage="COMPLETED",
            error_message=None,
        )
    )
    await db.commit()


# --------------------------------------------------------------------------------------
# Worker lifecycle
# --------------------------------------------------------------------------------------


async def on_startup(ctx: dict[str, Any]) -> None:
    # The arq CLI configures its own `arq.*` loggers; give ours a handler without touching
    # the root logger (which would print every arq line twice).
    app_logger = logging.getLogger("veritas")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        app_logger.addHandler(handler)
        app_logger.setLevel(logging.INFO)
        app_logger.propagate = False
    ctx["session_factory"] = AsyncSessionLocal
    ctx["resolver"] = EntityResolver()
    ctx["forensics"] = ForensicsEngine()
    # Load the embedding model before the first job instead of inside it.
    await asyncio.to_thread(get_embedding_service().embed_text, "warm up")
    logger.info("worker ready (extraction mode: %s)", describe_mode())


async def on_shutdown(ctx: dict[str, Any]) -> None:
    await engine.dispose()


class WorkerSettings:
    functions = [process_audit_job]  # noqa: RUF012 - ARQ reads these as class attributes
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    on_startup = on_startup
    on_shutdown = on_shutdown
    max_jobs = 4
    job_timeout = 180
    max_tries = 1  # failures are recorded on the job; POST /jobs/{id}/retry re-runs it
    # Windows event loops have no add_signal_handler; ARQ must not install handlers there.
    handle_signals = sys.platform != "win32"
