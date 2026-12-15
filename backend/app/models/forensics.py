"""SQLAlchemy 2.0 ORM models for the forensic auditing schema.

Invariants:
* Money is `Numeric(12, 2)`, quantities `Numeric(10, 3)`, rates `Numeric(5, 2)`. Never float.
* Enum-like columns are `String` columns guarded by named `CHECK` constraints.
* Every table has timezone-aware `created_at` / `updated_at` columns. A database trigger
  (see migration 001) keeps `updated_at` correct even for writes that bypass the ORM.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# --------------------------------------------------------------------------------------
# Domain vocabularies (shared with app.schemas.contracts)
# --------------------------------------------------------------------------------------


class ItemCategory(StrEnum):
    PHARMACY = "PHARMACY"
    DIAGNOSTIC = "DIAGNOSTIC"
    CONSUMABLE = "CONSUMABLE"
    PROCEDURE = "PROCEDURE"
    AUTO_LABOR = "AUTO_LABOR"
    AUTO_PART = "AUTO_PART"


class UnitOfMeasure(StrEnum):
    TAB = "TAB"
    STRIP = "STRIP"
    VIAL = "VIAL"
    TEST = "TEST"
    DAY = "DAY"
    HOUR = "HOUR"
    UNIT = "UNIT"


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    WARNING = "WARNING"
    INFO = "INFO"


class MatchMethod(StrEnum):
    EXACT_SKU = "EXACT_SKU"
    ALIAS = "ALIAS"
    TRIGRAM = "TRIGRAM"
    VECTOR = "VECTOR"
    LLM_ASSISTED = "LLM_ASSISTED"
    MANUAL = "MANUAL"
    UNMATCHED = "UNMATCHED"


class RuleCode(StrEnum):
    # Codes emitted by the Step 3 rule engine (app.forensics.rules).
    ARITHMETIC_MISMATCH = "ARITHMETIC_MISMATCH"
    PRICE_CEILING_EXCEEDED = "PRICE_CEILING_EXCEEDED"
    TAX_SLAB_VIOLATION = "TAX_SLAB_VIOLATION"
    UNBUNDLED_CONSUMABLE = "UNBUNDLED_CONSUMABLE"
    DUPLICATE_CHARGE = "DUPLICATE_CHARGE"
    DURATION_ANOMALY = "DURATION_ANOMALY"
    GRAND_TOTAL_MISMATCH = "GRAND_TOTAL_MISMATCH"
    # Legacy Step 1 codes. `audit_findings.rule_code` has no CHECK constraint, so these stay
    # valid for any rows already stored. The engine no longer emits them.
    PRICE_ABOVE_CEILING = "PRICE_ABOVE_CEILING"
    TAX_RATE_MISMATCH = "TAX_RATE_MISMATCH"
    TAX_AMOUNT_MISMATCH = "TAX_AMOUNT_MISMATCH"
    LINE_ARITHMETIC_MISMATCH = "LINE_ARITHMETIC_MISMATCH"
    DUPLICATE_LINE_ITEM = "DUPLICATE_LINE_ITEM"
    UNBUNDLED_CHARGE = "UNBUNDLED_CHARGE"
    QUANTITY_EXCEEDS_STAY = "QUANTITY_EXCEEDS_STAY"


def _in_clause(column: str, values: type[StrEnum]) -> str:
    quoted = ", ".join(f"'{member.value}'" for member in values)
    return f"{column} IN ({quoted})"


# --------------------------------------------------------------------------------------
# Declarative base
# --------------------------------------------------------------------------------------

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


class TimestampMixin:
    # eager_defaults: fetch server-generated timestamps with RETURNING, so code using
    # AsyncSession never lazy-loads them (which would raise MissingGreenlet).
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


# --------------------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------------------


class ReferenceItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Regulated catalogue entry, with its ceiling price and expected tax rate."""

    __tablename__ = "reference_items"

    sku_code: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(255), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    category: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    unit_of_measure: Mapped[str] = mapped_column(String(32), nullable=False)
    ceiling_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    expected_tax_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    regulatory_source: Mapped[str] = mapped_column(String(128), nullable=False)
    is_bundled_item: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(384), nullable=True)

    matched_line_items: Mapped[list[ExtractedLineItem]] = relationship(
        back_populates="matched_reference", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint("ceiling_price >= 0", name="ceiling_price_non_negative"),
        CheckConstraint(
            "expected_tax_rate >= 0 AND expected_tax_rate <= 100",
            name="expected_tax_rate_range",
        ),
        CheckConstraint(_in_clause("category", ItemCategory), name="category_valid"),
        CheckConstraint(_in_clause("unit_of_measure", UnitOfMeasure), name="unit_of_measure_valid"),
        CheckConstraint("jsonb_typeof(aliases) = 'array'", name="aliases_is_array"),
        Index(
            "ix_reference_items_canonical_name_trgm",
            "canonical_name",
            postgresql_using="gin",
            postgresql_ops={"canonical_name": "gin_trgm_ops"},
        ),
        Index(
            "ix_reference_items_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<ReferenceItem {self.sku_code} {self.canonical_name!r} "
            f"ceiling={self.ceiling_price}>"
        )


class AuditJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One uploaded bill, moving through the async pipeline."""

    __tablename__ = "audit_jobs"

    file_sha256: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    vendor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    invoice_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    invoice_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    admission_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
        nullable=False,
        default=JobStatus.QUEUED.value,
        server_default=text("'QUEUED'"),
    )
    current_stage: Mapped[str] = mapped_column(
        String(64), nullable=False, default="UPLOADED", server_default=text("'UPLOADED'")
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    stated_grand_total: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    total_billed: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    total_verified_fair: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    total_overcharge: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)

    line_items: Mapped[list[ExtractedLineItem]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by=lambda: [ExtractedLineItem.page_number, ExtractedLineItem.line_number],
    )
    findings: Mapped[list[AuditFinding]] = relationship(
        back_populates="job", cascade="all, delete-orphan", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint(
            "admission_days IS NULL OR admission_days > 0", name="admission_days_positive"
        ),
        CheckConstraint(_in_clause("status", JobStatus), name="status_valid"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_iso4217"),
        CheckConstraint("file_sha256 ~ '^[0-9a-f]{64}$'", name="file_sha256_hex"),
        CheckConstraint(
            "stated_grand_total IS NULL OR stated_grand_total >= 0",
            name="stated_grand_total_non_negative",
        ),
        CheckConstraint(
            "total_billed IS NULL OR total_billed >= 0", name="total_billed_non_negative"
        ),
        CheckConstraint(
            "total_verified_fair IS NULL OR total_verified_fair >= 0",
            name="total_verified_fair_non_negative",
        ),
    )

    def __repr__(self) -> str:
        return f"<AuditJob {self.id} {self.status}/{self.current_stage} {self.filename!r}>"


class ExtractedLineItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One line item as extracted (OCR/LLM), plus its resolved catalogue match."""

    __tablename__ = "extracted_line_items"

    job_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("audit_jobs.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    page_number: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    raw_description: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    tax_rate_applied: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    tax_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default=text("0.00")
    )
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    bbox: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    matched_reference_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("reference_items.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    match_confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    match_method: Mapped[str | None] = mapped_column(String(32), nullable=True)

    job: Mapped[AuditJob] = relationship(back_populates="line_items")
    matched_reference: Mapped[ReferenceItem | None] = relationship(
        back_populates="matched_line_items"
    )
    findings: Mapped[list[AuditFinding]] = relationship(
        back_populates="line_item", passive_deletes=True
    )

    __table_args__ = (
        UniqueConstraint("job_id", "page_number", "line_number"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
        CheckConstraint("tax_amount >= 0", name="tax_amount_non_negative"),
        CheckConstraint("line_total >= 0", name="line_total_non_negative"),
        CheckConstraint("line_number >= 1", name="line_number_positive"),
        CheckConstraint("page_number >= 1", name="page_number_positive"),
        CheckConstraint(
            "tax_rate_applied IS NULL OR (tax_rate_applied >= 0 AND tax_rate_applied <= 100)",
            name="tax_rate_applied_range",
        ),
        CheckConstraint(
            "match_confidence IS NULL OR (match_confidence >= 0 AND match_confidence <= 1)",
            name="match_confidence_range",
        ),
        CheckConstraint(
            "match_method IS NULL OR " + _in_clause("match_method", MatchMethod),
            name="match_method_valid",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<ExtractedLineItem p{self.page_number}#{self.line_number} "
            f"{self.raw_description!r} total={self.line_total}>"
        )


class AuditFinding(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A deterministic rule-engine finding. Always explainable and citable."""

    __tablename__ = "audit_findings"

    job_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("audit_jobs.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    line_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("extracted_line_items.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    rule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    billed_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    fair_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    overcharge_delta: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    citation: Mapped[str | None] = mapped_column(String(255), nullable=True)

    job: Mapped[AuditJob] = relationship(back_populates="findings")
    line_item: Mapped[ExtractedLineItem | None] = relationship(back_populates="findings")

    __table_args__ = (
        CheckConstraint(_in_clause("severity", Severity), name="severity_valid"),
        CheckConstraint("billed_amount >= 0", name="billed_amount_non_negative"),
        CheckConstraint("fair_amount >= 0", name="fair_amount_non_negative"),
        CheckConstraint("length(btrim(explanation)) > 0", name="explanation_not_blank"),
    )

    def __repr__(self) -> str:
        return f"<AuditFinding {self.rule_code} {self.severity} delta={self.overcharge_delta}>"
