"""Initial forensic schema: reference catalogue, audit jobs, extracted line items, findings.

Revision ID: 001_initial_schema
Revises:
Create Date: 2026-12-15 00:00:00+00:00

"""
from __future__ import annotations

from collections.abc import Sequence

import pgvector.sqlalchemy
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES: tuple[str, ...] = (
    "reference_items",
    "audit_jobs",
    "extracted_line_items",
    "audit_findings",
)


def _uuid_pk() -> sa.Column:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        server_default=sa.text("gen_random_uuid()"),
        nullable=False,
    )


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    # Extensions MUST exist before any Vector column, trigram index or HNSW index.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )

    # ----------------------------------------------------------------- reference_items
    op.create_table(
        "reference_items",
        _uuid_pk(),
        sa.Column("sku_code", sa.String(length=64), nullable=False),
        sa.Column("canonical_name", sa.String(length=255), nullable=False),
        sa.Column(
            "aliases",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("unit_of_measure", sa.String(length=32), nullable=False),
        sa.Column("ceiling_price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("expected_tax_rate", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("regulatory_source", sa.String(length=128), nullable=False),
        sa.Column(
            "is_bundled_item", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("embedding", pgvector.sqlalchemy.Vector(dim=384), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reference_items")),
        sa.CheckConstraint(
            "ceiling_price >= 0", name=op.f("ck_reference_items_ceiling_price_non_negative")
        ),
        sa.CheckConstraint(
            "expected_tax_rate >= 0 AND expected_tax_rate <= 100",
            name=op.f("ck_reference_items_expected_tax_rate_range"),
        ),
        sa.CheckConstraint(
            "category IN ('PHARMACY', 'DIAGNOSTIC', 'CONSUMABLE', 'PROCEDURE', "
            "'AUTO_LABOR', 'AUTO_PART')",
            name=op.f("ck_reference_items_category_valid"),
        ),
        sa.CheckConstraint(
            "unit_of_measure IN ('TAB', 'STRIP', 'VIAL', 'TEST', 'DAY', 'HOUR', 'UNIT')",
            name=op.f("ck_reference_items_unit_of_measure_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(aliases) = 'array'", name=op.f("ck_reference_items_aliases_is_array")
        ),
    )
    op.create_index(
        op.f("ix_reference_items_sku_code"), "reference_items", ["sku_code"], unique=True
    )
    op.create_index(
        op.f("ix_reference_items_category"), "reference_items", ["category"], unique=False
    )
    op.create_index(
        "ix_reference_items_canonical_name_trgm",
        "reference_items",
        ["canonical_name"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"canonical_name": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_reference_items_embedding_hnsw",
        "reference_items",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )

    # ----------------------------------------------------------------- audit_jobs
    op.create_table(
        "audit_jobs",
        _uuid_pk(),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("file_path", sa.String(length=512), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default=sa.text("'INR'"), nullable=False),
        sa.Column("vendor_name", sa.String(length=255), nullable=True),
        sa.Column("invoice_number", sa.String(length=128), nullable=True),
        sa.Column("invoice_date", sa.Date(), nullable=True),
        sa.Column("admission_days", sa.Integer(), nullable=True),
        sa.Column(
            "status", sa.String(length=32), server_default=sa.text("'QUEUED'"), nullable=False
        ),
        sa.Column(
            "current_stage",
            sa.String(length=64),
            server_default=sa.text("'UPLOADED'"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("stated_grand_total", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("total_billed", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("total_verified_fair", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("total_overcharge", sa.Numeric(precision=12, scale=2), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_jobs")),
        sa.CheckConstraint(
            "admission_days IS NULL OR admission_days > 0",
            name=op.f("ck_audit_jobs_admission_days_positive"),
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name=op.f("ck_audit_jobs_status_valid"),
        ),
        sa.CheckConstraint(
            "currency ~ '^[A-Z]{3}$'", name=op.f("ck_audit_jobs_currency_iso4217")
        ),
        sa.CheckConstraint(
            "file_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_audit_jobs_file_sha256_hex")
        ),
        sa.CheckConstraint(
            "stated_grand_total IS NULL OR stated_grand_total >= 0",
            name=op.f("ck_audit_jobs_stated_grand_total_non_negative"),
        ),
        sa.CheckConstraint(
            "total_billed IS NULL OR total_billed >= 0",
            name=op.f("ck_audit_jobs_total_billed_non_negative"),
        ),
        sa.CheckConstraint(
            "total_verified_fair IS NULL OR total_verified_fair >= 0",
            name=op.f("ck_audit_jobs_total_verified_fair_non_negative"),
        ),
    )
    op.create_index(op.f("ix_audit_jobs_file_sha256"), "audit_jobs", ["file_sha256"], unique=False)
    op.create_index(op.f("ix_audit_jobs_status"), "audit_jobs", ["status"], unique=False)

    # ----------------------------------------------------------------- extracted_line_items
    op.create_table(
        "extracted_line_items",
        _uuid_pk(),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.Column("page_number", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("raw_description", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=10, scale=3), nullable=False),
        sa.Column("unit_price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("tax_rate_applied", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column(
            "tax_amount",
            sa.Numeric(precision=12, scale=2),
            server_default=sa.text("0.00"),
            nullable=False,
        ),
        sa.Column("line_total", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("bbox", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("matched_reference_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("match_confidence", sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column("match_method", sa.String(length=32), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_extracted_line_items")),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["audit_jobs.id"],
            name=op.f("fk_extracted_line_items_job_id_audit_jobs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["matched_reference_id"],
            ["reference_items.id"],
            name=op.f("fk_extracted_line_items_matched_reference_id_reference_items"),
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "job_id",
            "page_number",
            "line_number",
            name=op.f("uq_extracted_line_items_job_id_page_number_line_number"),
        ),
        sa.CheckConstraint("quantity > 0", name=op.f("ck_extracted_line_items_quantity_positive")),
        sa.CheckConstraint(
            "unit_price >= 0", name=op.f("ck_extracted_line_items_unit_price_non_negative")
        ),
        sa.CheckConstraint(
            "tax_amount >= 0", name=op.f("ck_extracted_line_items_tax_amount_non_negative")
        ),
        sa.CheckConstraint(
            "line_total >= 0", name=op.f("ck_extracted_line_items_line_total_non_negative")
        ),
        sa.CheckConstraint(
            "line_number >= 1", name=op.f("ck_extracted_line_items_line_number_positive")
        ),
        sa.CheckConstraint(
            "page_number >= 1", name=op.f("ck_extracted_line_items_page_number_positive")
        ),
        sa.CheckConstraint(
            "tax_rate_applied IS NULL OR (tax_rate_applied >= 0 AND tax_rate_applied <= 100)",
            name=op.f("ck_extracted_line_items_tax_rate_applied_range"),
        ),
        sa.CheckConstraint(
            "match_confidence IS NULL OR (match_confidence >= 0 AND match_confidence <= 1)",
            name=op.f("ck_extracted_line_items_match_confidence_range"),
        ),
        sa.CheckConstraint(
            "match_method IS NULL OR match_method IN ('EXACT_SKU', 'ALIAS', 'TRIGRAM', "
            "'VECTOR', 'LLM_ASSISTED', 'MANUAL', 'UNMATCHED')",
            name=op.f("ck_extracted_line_items_match_method_valid"),
        ),
    )
    op.create_index(
        op.f("ix_extracted_line_items_job_id"), "extracted_line_items", ["job_id"], unique=False
    )
    op.create_index(
        op.f("ix_extracted_line_items_matched_reference_id"),
        "extracted_line_items",
        ["matched_reference_id"],
        unique=False,
    )

    # ----------------------------------------------------------------- audit_findings
    op.create_table(
        "audit_findings",
        _uuid_pk(),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("line_item_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rule_code", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("billed_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("fair_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("overcharge_delta", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("citation", sa.String(length=255), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_findings")),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["audit_jobs.id"],
            name=op.f("fk_audit_findings_job_id_audit_jobs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["line_item_id"],
            ["extracted_line_items.id"],
            name=op.f("fk_audit_findings_line_item_id_extracted_line_items"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "severity IN ('CRITICAL', 'WARNING', 'INFO')",
            name=op.f("ck_audit_findings_severity_valid"),
        ),
        sa.CheckConstraint(
            "billed_amount >= 0", name=op.f("ck_audit_findings_billed_amount_non_negative")
        ),
        sa.CheckConstraint(
            "fair_amount >= 0", name=op.f("ck_audit_findings_fair_amount_non_negative")
        ),
        sa.CheckConstraint(
            "length(btrim(explanation)) > 0", name=op.f("ck_audit_findings_explanation_not_blank")
        ),
    )
    op.create_index(
        op.f("ix_audit_findings_job_id"), "audit_findings", ["job_id"], unique=False
    )
    op.create_index(
        op.f("ix_audit_findings_line_item_id"), "audit_findings", ["line_item_id"], unique=False
    )

    # ----------------------------------------------------------------- updated_at triggers
    for table in TABLES:
        op.execute(
            f"CREATE TRIGGER trg_{table}_set_updated_at BEFORE UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_set_updated_at ON {table}")

    op.drop_index(op.f("ix_audit_findings_line_item_id"), table_name="audit_findings")
    op.drop_index(op.f("ix_audit_findings_job_id"), table_name="audit_findings")
    op.drop_table("audit_findings")

    op.drop_index(
        op.f("ix_extracted_line_items_matched_reference_id"), table_name="extracted_line_items"
    )
    op.drop_index(op.f("ix_extracted_line_items_job_id"), table_name="extracted_line_items")
    op.drop_table("extracted_line_items")

    op.drop_index(op.f("ix_audit_jobs_status"), table_name="audit_jobs")
    op.drop_index(op.f("ix_audit_jobs_file_sha256"), table_name="audit_jobs")
    op.drop_table("audit_jobs")

    op.drop_index(
        "ix_reference_items_embedding_hnsw",
        table_name="reference_items",
        postgresql_using="hnsw",
    )
    op.drop_index(
        "ix_reference_items_canonical_name_trgm",
        table_name="reference_items",
        postgresql_using="gin",
    )
    op.drop_index(op.f("ix_reference_items_category"), table_name="reference_items")
    op.drop_index(op.f("ix_reference_items_sku_code"), table_name="reference_items")
    op.drop_table("reference_items")

    op.execute("DROP FUNCTION IF EXISTS set_updated_at()")
    # The `vector` and `pg_trgm` extensions are kept on purpose: they are database-wide and
    # other schemas may depend on them. Dropping them is a DBA decision, not a migration's.
