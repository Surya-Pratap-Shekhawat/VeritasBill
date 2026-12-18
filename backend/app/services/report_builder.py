"""Assemble the audit report from database state alone.

Line verdicts are not stored: they are recomputed by the deterministic `ForensicsEngine`
from the persisted line items, their catalogue references and the job's metadata. This is
the "reproducible from database state alone" invariant in practice. The effective
(pack-scaled) ceiling is rederived the same way the resolver derived it.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.forensics.engine import ForensicsEngine
from app.models.forensics import AuditJob, ExtractedLineItem, JobStatus
from app.schemas.contracts import (
    AuditReportResponse,
    LineAuditVerdict,
    ResolvedLineItem,
    RuleFindingOut,
)
from app.services.entity_resolver import effective_ceiling
from app.services.ocr_pipeline import DocumentError, DocumentInfo, inspect_document
from app.services.text_normalizer import extract_pack_multiplier

logger = logging.getLogger("veritas.report")


def resolved_from_orm(row: ExtractedLineItem) -> ResolvedLineItem:
    """An ORM line item (with `matched_reference` loaded) as a rule-engine input."""
    item = ResolvedLineItem.model_validate(row)
    reference = row.matched_reference
    if reference is None:
        return item
    return item.model_copy(
        update={
            "unit_of_measure": reference.unit_of_measure,
            "effective_ceiling_price": effective_ceiling(
                reference, extract_pack_multiplier(row.raw_description)
            ),
        }
    )


def recompute_verdicts(job: AuditJob, items: list[ResolvedLineItem]) -> list[LineAuditVerdict]:
    if job.status != JobStatus.COMPLETED.value or not items:
        return []
    try:
        result = ForensicsEngine().audit(
            items,
            job.stated_grand_total,
            job.admission_days,
            job.currency,
            invoice_date=job.invoice_date,
        )
    except ValueError:
        logger.exception("could not recompute verdicts for job %s", job.id)
        return []
    return result.line_verdicts


def document_info(file_path: str) -> DocumentInfo | None:
    if not Path(file_path).is_file():
        return None
    try:
        return inspect_document(file_path)
    except DocumentError:
        return None


def build_report(job: AuditJob, info: DocumentInfo | None) -> AuditReportResponse:
    """`job` must have `line_items` (+ `matched_reference`) and `findings` loaded."""
    rows = sorted(job.line_items, key=lambda r: (r.page_number, r.line_number))
    items = [resolved_from_orm(row) for row in rows]
    positions: dict[object, tuple[int | None, int | None]] = {
        row.id: (row.page_number, row.line_number) for row in rows
    }

    findings: list[RuleFindingOut] = []
    for finding in job.findings:
        page, line = positions.get(finding.line_item_id, (None, None))
        findings.append(
            RuleFindingOut(
                id=finding.id,
                job_id=finding.job_id,
                line_item_id=finding.line_item_id,
                rule_code=finding.rule_code,
                severity=finding.severity,
                line_number=line,
                page_number=page,
                billed_amount=finding.billed_amount,
                fair_amount=finding.fair_amount,
                overcharge_delta=finding.overcharge_delta,
                explanation=finding.explanation,
                citation=finding.citation,
                created_at=finding.created_at,
            )
        )
    inf = 10**9
    findings.sort(key=lambda f: (f.page_number or inf, f.line_number or inf, f.rule_code.value))

    data: dict[str, Any] = {
        "job_id": job.id,
        "status": job.status,
        "current_stage": job.current_stage,
        "filename": job.filename,
        "file_sha256": job.file_sha256,
        "currency": job.currency,
        "vendor_name": job.vendor_name,
        "invoice_number": job.invoice_number,
        "invoice_date": job.invoice_date,
        "admission_days": job.admission_days,
        "error_message": job.error_message,
        "stated_grand_total": job.stated_grand_total,
        "total_billed": job.total_billed,
        "total_verified_fair": job.total_verified_fair,
        "total_overcharge": job.total_overcharge,
        "line_items": items,
        "findings": findings,
        "line_verdicts": recompute_verdicts(job, items),
        "total_pages": info.page_count if info else None,
        "file_mime_type": info.mime_type if info else None,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }
    return AuditReportResponse.model_validate(data)


__all__ = ["build_report", "document_info", "recompute_verdicts", "resolved_from_orm"]
