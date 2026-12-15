"""Step 1 verification: dirty-data contracts, geometry clamping, ORM registration, migration SQL."""

from __future__ import annotations

import io
import re
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import CheckConstraint, Numeric, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

from alembic import command
from app.models import AuditFinding, AuditJob, Base, ExtractedLineItem, ReferenceItem
from app.schemas.contracts import (
    AuditReportResponse,
    BoundingBox,
    CleanDecimal,
    CleanQuantity,
    DocumentExtractionResult,
    NullableCleanDecimal,
    OptionalCleanDecimal,
    RawExtractedItem,
    ResolvedLineItem,
    RuleFindingOut,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]

clean_decimal = TypeAdapter(CleanDecimal)
optional_decimal = TypeAdapter(OptionalCleanDecimal)
nullable_decimal = TypeAdapter(NullableCleanDecimal)
clean_quantity = TypeAdapter(CleanQuantity)


def _item(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "line_number": 1,
        "raw_description": "Paracetamol 500mg Tab",
        "quantity": "10",
        "unit_price": "₹2.50",
        "line_total": "25.00",
    }
    base.update(overrides)
    return base


# ======================================================================================
# 1. Dirty OCR currency strings parse into exact Decimals
# ======================================================================================


class TestDirtyCurrencyParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("₹1,250.50", Decimal("1250.50")),
            ("Rs. 400/-", Decimal("400.00")),
            ("Rs 400", Decimal("400.00")),
            ("Rs.1,00,000.00", Decimal("100000.00")),  # Indian lakh grouping
            ("INR 99.999", Decimal("100.00")),  # ROUND_HALF_UP
            ("$ 12.345", Decimal("12.35")),
            ("€ 7", Decimal("7.00")),
            ("£0.005", Decimal("0.01")),
            ("USD 1 234.5", Decimal("1234.50")),
            ("  450.00/=  ", Decimal("450.00")),
            ("(1,250.00)", Decimal("-1250.00")),
            (1250, Decimal("1250.00")),
            (0.1, Decimal("0.10")),
            (Decimal("3.14159"), Decimal("3.14")),
        ],
    )
    def test_clean_decimal_parses_exactly(self, raw: object, expected: Decimal) -> None:
        result = clean_decimal.validate_python(raw)
        assert isinstance(result, Decimal)
        assert result == expected
        assert result.as_tuple().exponent == -2

    @pytest.mark.parametrize("raw", ["-", "N/A", "n/a", "nil", "NIL", "", "  ", None, "—"])
    def test_optional_clean_decimal_blanks_become_zero(self, raw: object) -> None:
        result = optional_decimal.validate_python(raw)
        assert result == Decimal("0.00")
        assert str(result) == "0.00"

    @pytest.mark.parametrize("raw", ["-", "N/A", "nil", "", None])
    def test_nullable_clean_decimal_blanks_become_none(self, raw: object) -> None:
        assert nullable_decimal.validate_python(raw) is None

    def test_optional_clean_decimal_still_cleans_real_values(self) -> None:
        assert optional_decimal.validate_python("Rs. 18.90/-") == Decimal("18.90")

    def test_line_item_parses_dirty_fields(self) -> None:
        item = RawExtractedItem.model_validate(
            _item(
                quantity="2 nos",
                unit_price="₹1,250.50",
                tax_rate_applied="12%",
                tax_amount="-",
                line_total="Rs. 2,501/-",
            )
        )
        assert item.quantity == Decimal("2.000")
        assert item.unit_price == Decimal("1250.50")
        assert item.tax_rate_applied == Decimal("12.00")
        assert item.tax_amount == Decimal("0.00")
        assert item.line_total == Decimal("2501.00")

    def test_missing_tax_rate_stays_unknown_not_zero(self) -> None:
        item = RawExtractedItem.model_validate(_item(tax_rate_applied="N/A", tax_amount="N/A"))
        assert item.tax_rate_applied is None
        assert item.tax_amount == Decimal("0.00")

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2 nos", Decimal("2.000")),
            ("10 TAB", Decimal("10.000")),
            ("1.5 hrs", Decimal("1.500")),
            ("3 strip(s)", Decimal("3.000")),
            ("x4", Decimal("4.000")),
            ("0.0005", Decimal("0.001")),
            (7, Decimal("7.000")),
        ],
    )
    def test_clean_quantity(self, raw: object, expected: Decimal) -> None:
        result = clean_quantity.validate_python(raw)
        assert result == expected
        assert result.as_tuple().exponent == -3

    def test_money_serialises_as_exact_string(self) -> None:
        item = RawExtractedItem.model_validate(_item(unit_price="₹1,250.50"))
        payload = item.model_dump(mode="json")
        assert payload["unit_price"] == "1250.50"
        assert payload["quantity"] == "10.000"


# ======================================================================================
# 2. Invalid values are rejected
# ======================================================================================


class TestRejection:
    @pytest.mark.parametrize(
        "raw", ["NaN", "nan", "Infinity", "-Infinity", "inf", float("nan"), float("inf")]
    )
    def test_non_finite_rejected(self, raw: object) -> None:
        with pytest.raises(ValidationError):
            clean_decimal.validate_python(raw)

    @pytest.mark.parametrize("raw", ["NaN", "Infinity", float("nan")])
    def test_non_finite_rejected_on_line_item(self, raw: object) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(unit_price=raw))

    @pytest.mark.parametrize("raw", ["abc", "12.3.4", "1e5", "-", "N/A", "", None, True, [1]])
    def test_strict_money_rejects_garbage_and_blanks(self, raw: object) -> None:
        with pytest.raises(ValidationError):
            clean_decimal.validate_python(raw)

    @pytest.mark.parametrize("field", ["unit_price", "line_total"])
    def test_negative_prices_rejected(self, field: str) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(**{field: "-10.00"}))

    def test_negative_tax_amount_rejected(self) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(tax_amount="-1"))

    @pytest.mark.parametrize("rate", ["101", "-5%"])
    def test_out_of_range_tax_rate_rejected(self, rate: str) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(tax_rate_applied=rate))

    @pytest.mark.parametrize("qty", [0, "0", "0 nos", "-2", "0.0004", "NaN", "nos", ""])
    def test_zero_negative_or_garbage_quantity_rejected(self, qty: object) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(quantity=qty))

    def test_amount_exceeding_numeric_12_2_rejected(self) -> None:
        with pytest.raises(ValidationError):
            clean_decimal.validate_python("99,999,999,999.00")

    def test_empty_items_rejected(self) -> None:
        with pytest.raises(ValidationError):
            DocumentExtractionResult.model_validate({"stated_grand_total": "100", "items": []})

    def test_blank_description_rejected(self) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(raw_description="   "))

    def test_line_number_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            RawExtractedItem.model_validate(_item(line_number=0))

    def test_duplicate_line_positions_rejected(self) -> None:
        with pytest.raises(ValidationError, match="duplicate"):
            DocumentExtractionResult.model_validate(
                {"stated_grand_total": "50", "items": [_item(), _item()]}
            )

    def test_negative_grand_total_rejected(self) -> None:
        with pytest.raises(ValidationError):
            DocumentExtractionResult.model_validate(
                {"stated_grand_total": "-1", "items": [_item()]}
            )


# ======================================================================================
# 3. Bounding boxes clamp into [0, 1] with positive width/height
# ======================================================================================


class TestBoundingBox:
    def test_out_of_bounds_box_is_clamped(self) -> None:
        box = BoundingBox.model_validate({"x1": -0.02, "y1": 0.3, "x2": 1.05, "y2": 0.3})
        for coord in (box.x1, box.y1, box.x2, box.y2):
            assert 0.0 <= coord <= 1.0
        assert box.x1 == 0.0
        assert box.x2 == 1.0
        assert box.y1 == pytest.approx(0.3)
        assert box.y2 == pytest.approx(0.302)
        assert box.width > 0
        assert box.height > 0
        assert box.height == pytest.approx(0.002)

    def test_degenerate_box_at_page_edge_stays_in_bounds(self) -> None:
        box = BoundingBox.model_validate({"x1": 1.2, "y1": 1.0, "x2": 1.5, "y2": 1.0})
        assert box.x2 == 1.0 and box.y2 == 1.0
        assert box.x1 == pytest.approx(0.998)
        assert box.width > 0 and box.height > 0

    def test_inverted_coordinates_are_swapped(self) -> None:
        box = BoundingBox.model_validate({"x1": 0.8, "y1": 0.6, "x2": 0.2, "y2": 0.4})
        assert (box.x1, box.y1, box.x2, box.y2) == (0.2, 0.4, 0.8, 0.6)

    def test_sequence_input_is_accepted(self) -> None:
        box = BoundingBox.model_validate([0.1, 0.2, 0.3, 0.4])
        assert box.x2 == 0.3

    @pytest.mark.parametrize(
        "data",
        [
            {"x1": float("nan"), "y1": 0, "x2": 1, "y2": 1},
            {"x1": 0, "y1": 0, "x2": 1},
            {"x1": "left", "y1": 0, "x2": 1, "y2": 1},
            [0.1, 0.2, 0.3],
        ],
    )
    def test_invalid_boxes_rejected(self, data: object) -> None:
        with pytest.raises(ValidationError):
            BoundingBox.model_validate(data)

    def test_bbox_clamped_inside_line_item(self) -> None:
        item = RawExtractedItem.model_validate(
            _item(bbox={"x1": -0.02, "y1": 0.3, "x2": 1.05, "y2": 0.3})
        )
        assert item.bbox is not None
        assert item.bbox.width > 0 and item.bbox.height > 0


# ======================================================================================
# Document-level parsing and downstream contracts
# ======================================================================================


class TestDocumentAndDownstreamContracts:
    def test_full_document_parses(self) -> None:
        doc = DocumentExtractionResult.model_validate(
            {
                "vendor_name": "  City Care Hospital  ",
                "invoice_number": "N/A",
                "invoice_date": "05/03/2026",
                "currency": "₹",
                "admission_days": "3 days",
                "stated_grand_total": "₹ 1,275.50/-",
                "items": [
                    _item(),
                    _item(line_number=2, unit_price="1,250.50", line_total="1,250.50"),
                ],
            }
        )
        assert doc.vendor_name == "City Care Hospital"
        assert doc.invoice_number is None
        assert doc.invoice_date is not None
        assert (doc.invoice_date.day, doc.invoice_date.month) == (5, 3)  # day-first
        assert doc.currency == "INR"
        assert doc.admission_days == 3
        assert doc.stated_grand_total == Decimal("1275.50")

    def test_rule_finding_delta_must_be_consistent(self) -> None:
        ok = RuleFindingOut(
            rule_code="PRICE_ABOVE_CEILING",
            severity="CRITICAL",
            billed_amount="₹500",
            fair_amount="320.40",
            overcharge_delta="179.60",
            explanation="Unit price exceeds the NPPA ceiling.",
            citation="NPPA DPCO 2013 S.O. 1234(E)",
        )
        assert ok.overcharge_delta == Decimal("179.60")
        with pytest.raises(ValidationError):
            RuleFindingOut(
                rule_code="PRICE_ABOVE_CEILING",
                severity="CRITICAL",
                billed_amount="500",
                fair_amount="320.40",
                overcharge_delta="100.00",
                explanation="Inconsistent delta.",
            )

    def test_resolved_line_item_rejects_unmatched_with_reference(self) -> None:
        with pytest.raises(ValidationError):
            ResolvedLineItem.model_validate(
                _item(match_method="UNMATCHED", matched_reference_id=uuid.uuid4())
            )

    def test_report_summary_is_derived(self) -> None:
        ref_id = uuid.uuid4()
        report = AuditReportResponse.model_validate(
            {
                "id": uuid.uuid4(),
                "status": "COMPLETED",
                "current_stage": "DONE",
                "filename": "bill.pdf",
                "file_sha256": "a" * 64,
                "total_overcharge": "-",
                "line_items": [
                    _item(
                        matched_reference_id=ref_id,
                        match_method="TRIGRAM",
                        match_confidence=0.91,
                    ),
                    _item(line_number=2, match_method="UNMATCHED"),
                ],
                "findings": [
                    {
                        "rule_code": "PRICE_ABOVE_CEILING",
                        "severity": "CRITICAL",
                        "billed_amount": "25.00",
                        "fair_amount": "20.00",
                        "overcharge_delta": "5.00",
                        "explanation": "Above ceiling.",
                    }
                ],
            }
        )
        assert report.total_overcharge is None
        assert report.line_items[0].match_confidence == Decimal("0.9100")
        summary = report.model_dump(mode="json")["summary"]
        assert summary == {
            "total_line_items": 2,
            "matched_line_items": 1,
            "unmatched_line_items": 1,
            "critical_findings": 1,
            "warning_findings": 0,
            "info_findings": 0,
        }


# ======================================================================================
# 4. ORM models register on Base.metadata and compile to PostgreSQL DDL
# ======================================================================================

EXPECTED_TABLES = {
    "reference_items": ReferenceItem,
    "audit_jobs": AuditJob,
    "extracted_line_items": ExtractedLineItem,
    "audit_findings": AuditFinding,
}


class TestOrmRegistration:
    def test_all_four_models_registered(self) -> None:
        assert set(EXPECTED_TABLES) <= set(Base.metadata.tables)
        for name, model in EXPECTED_TABLES.items():
            assert model.__table__ is Base.metadata.tables[name]

    def test_mappers_configure(self) -> None:
        configure_mappers()

    @pytest.mark.parametrize("table_name", list(EXPECTED_TABLES))
    def test_every_table_has_tz_timestamps_and_uuid_pk(self, table_name: str) -> None:
        table = Base.metadata.tables[table_name]
        assert [c.name for c in table.primary_key.columns] == ["id"]
        for column in ("created_at", "updated_at"):
            assert table.c[column].type.timezone is True
            assert table.c[column].nullable is False

    def test_money_columns_are_numeric_12_2(self) -> None:
        money = {
            "reference_items": ["ceiling_price"],
            "audit_jobs": [
                "stated_grand_total",
                "total_billed",
                "total_verified_fair",
                "total_overcharge",
            ],
            "extracted_line_items": ["unit_price", "tax_amount", "line_total"],
            "audit_findings": ["billed_amount", "fair_amount", "overcharge_delta"],
        }
        for table_name, columns in money.items():
            for column_name in columns:
                col_type = Base.metadata.tables[table_name].c[column_name].type
                assert isinstance(col_type, Numeric)
                assert (col_type.precision, col_type.scale) == (12, 2), column_name
        qty = Base.metadata.tables["extracted_line_items"].c["quantity"].type
        assert (qty.precision, qty.scale) == (10, 3)

    def test_required_constraints_present(self) -> None:
        def checks(table_name: str) -> set[str]:
            return {
                str(c.sqltext)
                for c in Base.metadata.tables[table_name].constraints
                if isinstance(c, CheckConstraint)
            }

        assert "ceiling_price >= 0" in checks("reference_items")
        assert "expected_tax_rate >= 0 AND expected_tax_rate <= 100" in checks("reference_items")
        assert "admission_days IS NULL OR admission_days > 0" in checks("audit_jobs")
        assert {
            "quantity > 0",
            "unit_price >= 0",
            "tax_amount >= 0",
            "line_total >= 0",
        } <= checks("extracted_line_items")

        uniques = [
            tuple(c.name for c in uc.columns)
            for uc in Base.metadata.tables["extracted_line_items"].constraints
            if isinstance(uc, UniqueConstraint)
        ]
        assert ("job_id", "page_number", "line_number") in uniques

    def test_foreign_key_delete_rules(self) -> None:
        def ondelete(table_name: str, column_name: str) -> str | None:
            (fk,) = Base.metadata.tables[table_name].c[column_name].foreign_keys
            return fk.ondelete

        assert ondelete("extracted_line_items", "job_id") == "CASCADE"
        assert ondelete("extracted_line_items", "matched_reference_id") == "SET NULL"
        assert ondelete("audit_findings", "job_id") == "CASCADE"
        assert ondelete("audit_findings", "line_item_id") == "CASCADE"

    def test_postgres_ddl_compiles_with_trgm_and_hnsw_indexes(self) -> None:
        dialect = postgresql.dialect()
        for table in Base.metadata.sorted_tables:
            str(CreateTable(table).compile(dialect=dialect))
        index_ddl = {
            ix.name: str(CreateIndex(ix).compile(dialect=dialect))
            for ix in Base.metadata.tables["reference_items"].indexes
        }
        assert "USING gin (canonical_name gin_trgm_ops)" in index_ddl[
            "ix_reference_items_canonical_name_trgm"
        ]
        hnsw = index_ddl["ix_reference_items_embedding_hnsw"]
        assert "USING hnsw (embedding vector_cosine_ops)" in hnsw
        assert "m = 16" in hnsw and "ef_construction = 64" in hnsw


# ======================================================================================
# Migration 001 renders offline and matches the ORM
# ======================================================================================


@pytest.fixture(scope="module")
def migration_sql() -> str:
    buffer = io.StringIO()
    cfg = Config(str(BACKEND_DIR / "alembic.ini"), output_buffer=buffer)
    command.upgrade(cfg, "head", sql=True)
    return buffer.getvalue()


class TestMigration:
    def test_extensions_created_before_tables(self, migration_sql: str) -> None:
        vector_at = migration_sql.index("CREATE EXTENSION IF NOT EXISTS vector")
        trgm_at = migration_sql.index("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        first_table_at = migration_sql.index("CREATE TABLE reference_items")
        assert vector_at < first_table_at
        assert trgm_at < first_table_at

    def test_every_orm_column_exists_in_migration(self, migration_sql: str) -> None:
        for table in Base.metadata.sorted_tables:
            match = re.search(
                rf"CREATE TABLE {table.name} \((.*?)\n\);", migration_sql, flags=re.DOTALL
            )
            assert match, f"CREATE TABLE {table.name} missing from migration"
            body = match.group(1)
            for column in table.columns:
                assert re.search(rf"^\s+{column.name} ", body, flags=re.MULTILINE), (
                    f"{table.name}.{column.name} missing from migration"
                )
            for constraint in table.constraints:
                if constraint.name and not str(constraint.name).startswith("pk_"):
                    assert str(constraint.name) in body, f"{constraint.name} missing"

    def test_every_orm_index_exists_in_migration(self, migration_sql: str) -> None:
        for table in Base.metadata.sorted_tables:
            for index in table.indexes:
                assert f"INDEX {index.name} ON {table.name}" in migration_sql, index.name

    def test_hnsw_and_trigram_indexes_rendered(self, migration_sql: str) -> None:
        assert "USING gin (canonical_name gin_trgm_ops)" in migration_sql
        assert "USING hnsw (embedding vector_cosine_ops)" in migration_sql
        assert "VECTOR(384)" in migration_sql
