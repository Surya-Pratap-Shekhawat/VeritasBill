"""Step 4 verification: API, ARQ task, OCR, structured extraction and SSE.

Synthetic bills are generated in memory with PyMuPDF. Each carries a random reference so
its SHA-256 is new on every run (the upload cache must not hit jobs from earlier runs).
Tests marked `live_db` need the docker-compose PostgreSQL + Redis and skip without them.
"""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pymupdf
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.main import app
from app.schemas.contracts import BoundingBox
from app.scripts.seed_reference_data import seed_reference_data
from app.services.llm_extractor import (
    TOOL_NAME,
    ExtractionError,
    extract_deterministic,
    extract_structured_bill,
    format_blocks_for_prompt,
    group_rows,
    parse_header_roles,
)
from app.services.ocr_pipeline import (
    WORD_GAP_SPACE_RATIO,
    DocumentError,
    OcrTextBlock,
    extract_document_blocks,
    inspect_document,
    render_page_png,
    respace_line,
    rotate_expanded,
    sniff_mime,
)
from app.worker.progress import job_channel
from app.worker.tasks import WorkerSettings, process_audit_job

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
BILL_ROWS = (
    ("1", "Augmentin 625 Duo", "10", "30.00", "300.00"),  # ceiling 20.40/TAB -> overcharged
    ("2", "Complete Blood Count (CBC)", "1", "150.00", "150.00"),
    ("3", "Dolo 650", "15", "2.04", "30.60"),
    ("4", "Hemogram", "1", "150.00", "150.00"),  # same test as CBC -> duplicate
    ("5", "ICU Charges", "2", "5400.00", "10800.00"),
)
GRAND_TOTAL = Decimal("11430.60")


# --------------------------------------------------------------------------------------
# Synthetic documents
# --------------------------------------------------------------------------------------


def make_bill_pdf(rows: tuple[tuple[str, ...], ...] = BILL_ROWS, *, nonce: str | None = None,
                  grand_total: str = "11430.60") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60.0

    def put(x: float, value: str, size: float = 10) -> None:
        page.insert_text((x, y), value, fontsize=size, fontname="helv")

    put(50, "CITY CARE MULTISPECIALITY HOSPITAL", 15)
    y += 18
    put(50, "12 MG Road, Bengaluru 560001  GSTIN 29ABCDE1234F1Z5")
    y += 26
    put(50, f"Invoice No: INV-2026-0042   Ref {nonce or uuid.uuid4().hex[:12]}")
    put(380, "Date: 15/12/2026")
    y += 16
    put(50, "Patient: R. Sharma   UHID 778812")
    put(380, "Length of Stay: 3 days")
    y += 30
    columns = (50, 90, 330, 400, 490)
    for x, heading in zip(columns, ("S.No", "Description", "Qty", "Rate", "Amount"), strict=True):
        put(x, heading)
    y += 18
    for row in rows:
        for x, value in zip(columns, row, strict=True):
            put(x, value)
        y += 16
    y += 10
    put(330, f"Grand Total: Rs. {grand_total}", 11)
    y += 30
    put(50, "Thank you. Get well soon.")
    data = doc.tobytes()
    doc.close()
    return data


def make_letter_pdf() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text(
        (72, 100),
        f"Dear patient, this is a discharge summary letter with no charges listed at all. "
        f"Please follow up with your doctor next week. Ref {uuid.uuid4().hex[:8]}",
        fontsize=9,
    )
    data = doc.tobytes()
    doc.close()
    return data


def tilted_scan_jpeg(pdf_bytes: bytes, degrees: float = 4.0) -> bytes:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    png = doc[0].get_pixmap(dpi=200).tobytes("png")
    doc.close()
    image = Image.open(io.BytesIO(png)).rotate(degrees, expand=False, fillcolor="white")
    out = io.BytesIO()
    image.convert("RGB").save(out, format="JPEG", quality=90)
    return out.getvalue()


# Lines whose word joins RapidOCR merged on rotated scans before the re-spacing fix.
RECEIPT_LINES = (
    ("CITY CARE MULTISPECIALITY HOSPITAL", 12.5),
    ("12 MG Road, Bengaluru 560001 GSTIN 29ABCDE1234F1Z5", 8.5),
    ("Invoice No: INV-2026-0042 Ref OPD", 9.5),
    ("Date: 15/12/2026 Length of Stay: 3 days", 9.5),
    ("Dolo 650 Tablet 15 x 2.04 = 30.60", 9.5),
    ("Grand Total: Rs. 11,430.60", 10.5),
    ("Thank you. Get well soon.", 9.5),
)
MERGED_FORMS = ("CITYCARE", "CAREMULTI", "MULTISPECIALITYHOSPITAL", "0042Ref", "560001GSTIN",
                "Bengaluru560001", "No:INV", "RefOPD", "Total:Rs")


def rotated_receipt_jpeg(degrees: float) -> bytes:
    """A synthetic receipt scanned `degrees` off level: 200 dpi JPEG, white fill, uncropped.

    At +-6 degrees these settings make RapidOCR drop the spaces in "CITY CARE" / "CARE MULTI"
    unless `respace_line` restores them (checked: the test fails with re-spacing disabled).
    """
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=260)
    y = 30.0
    for line, size in RECEIPT_LINES:
        page.insert_text((18, y), line, fontsize=size, fontname="helv")
        y += size * 2.3
    png = page.get_pixmap(dpi=200).tobytes("png")
    doc.close()
    image = Image.open(io.BytesIO(png)).convert("RGB")
    rotated = image.rotate(degrees, resample=Image.Resampling.BICUBIC, expand=True,
                           fillcolor="white")
    out = io.BytesIO()
    rotated.save(out, format="JPEG", quality=85)
    return out.getvalue()


def block(block_id: int, text: str, x1: float, y1: float, x2: float, y2: float,
          page: int = 1) -> OcrTextBlock:
    return OcrTextBlock(
        block_id=block_id, page_number=page, text=text,
        bbox=BoundingBox(x1=x1, y1=y1, x2=x2, y2=y2), confidence=Decimal("0.9900"),
    )


# ======================================================================================
# 1. OCR pipeline (no database)
# ======================================================================================


class TestOcrPipeline:
    def test_magic_bytes(self) -> None:
        assert sniff_mime(b"%PDF-1.7") == "application/pdf"
        assert sniff_mime(PNG_MAGIC + b"rest") == "image/png"
        assert sniff_mime(b"\xff\xd8\xff\xe0") == "image/jpeg"
        assert sniff_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
        assert sniff_mime(b"hello world") is None

    def test_corrupt_and_disguised_files_rejected(self, tmp_path: Path) -> None:
        fake = tmp_path / "bill.pdf"
        fake.write_text("this is plain text pretending to be a PDF")
        with pytest.raises(DocumentError, match="not a supported document"):
            inspect_document(fake)
        broken = tmp_path / "broken.pdf"
        broken.write_bytes(b"%PDF-1.7\n garbage that is not a pdf body")
        with pytest.raises(DocumentError):
            inspect_document(broken)
        assert issubclass(DocumentError, ValueError)

    def test_digital_pdf_lines_and_render(self, tmp_path: Path) -> None:
        path = tmp_path / "bill.pdf"
        path.write_bytes(make_bill_pdf(nonce="fixed"))
        pages, blocks = extract_document_blocks(path)
        assert pages == 1
        assert [b.block_id for b in blocks] == list(range(1, len(blocks) + 1))
        assert all(b.confidence == Decimal("1.0000") for b in blocks)
        texts = [b.text for b in blocks]
        assert "1 Augmentin 625 Duo 10 30.00 300.00" in texts  # one block per visual line
        for b in blocks:
            assert 0.0 <= b.bbox.x1 < b.bbox.x2 <= 1.0
            assert 0.0 <= b.bbox.y1 < b.bbox.y2 <= 1.0

        png = render_page_png(path, 1)
        assert png.startswith(PNG_MAGIC)
        with pytest.raises(DocumentError, match="out of range"):
            render_page_png(path, 2)

    def test_tilted_scan_is_deskewed_and_read(self, tmp_path: Path) -> None:
        path = tmp_path / "scan.jpg"
        path.write_bytes(tilted_scan_jpeg(make_bill_pdf(nonce="fixed")))
        pages, blocks = extract_document_blocks(path)
        assert pages == 1
        assert blocks and all(Decimal("0") <= b.confidence <= Decimal("1") for b in blocks)
        result = extract_deterministic(blocks)
        assert [(i.raw_description, i.quantity, i.unit_price, i.line_total) for i in result.items] \
            == [(r[1], Decimal(r[2]), Decimal(r[3]), Decimal(r[4])) for r in BILL_ROWS]
        assert result.stated_grand_total == GRAND_TOTAL
        assert render_page_png(path, 1).startswith(PNG_MAGIC)


    @pytest.mark.parametrize("degrees", [6.0, -6.0])
    def test_rotated_receipt_keeps_word_spaces(self, tmp_path: Path, degrees: float) -> None:
        path = tmp_path / f"receipt_{degrees}.jpg"
        path.write_bytes(rotated_receipt_jpeg(degrees))
        _, blocks = extract_document_blocks(path)
        rows = [row.text for row in group_rows(blocks)]
        joined = " | ".join(rows)
        for merged in MERGED_FORMS:
            assert merged not in joined, f"{merged!r} merged in: {joined}"
        for phrase in (
            "CITY CARE MULTISPECIALITY HOSPITAL",
            "Bengaluru 560001 GSTIN 29ABCDE1234F1Z5",  # the GSTIN code itself is never split
            "Invoice No: INV-2026-0042 Ref OPD",
            "11,430.60",  # numbers are never split
        ):
            assert phrase in joined, f"{phrase!r} not in: {joined}"
        # No false splits either ("T otal", "29ABCDE 1234F1Z5", "INV -2026"): every line exact.
        assert sorted(b.text for b in blocks) == sorted(line for line, _ in RECEIPT_LINES)
        assert rows[0] == "CITY CARE MULTISPECIALITY HOSPITAL"  # title keeps its own row

    def test_deskew_uses_white_expanded_canvas(self) -> None:
        h, w = 300, 400
        page = np.full((h, w), 255, dtype=np.uint8)
        for y, x in ((4, 4), (4, w - 16), (h - 16, 4), (h - 16, w - 16)):
            page[y : y + 12, x : x + 12] = 0  # ink touching each corner
        ink_before = int((page < 128).sum())

        rotated, matrix = rotate_expanded(page, 6.0)
        assert rotated.shape[0] > h and rotated.shape[1] > w  # canvas grew
        for corner in (rotated[0, 0], rotated[0, -1], rotated[-1, 0], rotated[-1, -1]):
            assert corner == 255  # white padding, never black wedges
        assert abs(int((rotated < 128).sum()) - ink_before) <= 0.15 * ink_before  # no clipping
        # The same rotation on the original canvas loses corner ink: what this guards against.
        same = cv2.warpAffine(page, cv2.getRotationMatrix2D((w / 2, h / 2), 6.0, 1.0), (w, h),
                              borderValue=(255, 255, 255))
        assert int((same < 128).sum()) < 0.75 * ink_before
        # The forward matrix maps the page centre onto the centre of the grown canvas.
        centre = matrix @ np.array([w / 2, h / 2, 1.0])
        assert centre == pytest.approx([rotated.shape[1] / 2, rotated.shape[0] / 2], abs=1.0)


class TestRespaceLine:
    """`respace_line` on hand-built word boxes and blank-column runs (pixels, acw = 10)."""

    ACW = 10.0
    WIDE = 10.0 * WORD_GAP_SPACE_RATIO + 2  # a blank run just over the threshold
    NARROW = 10.0 * WORD_GAP_SPACE_RATIO - 1

    def test_dropped_space_restored_from_blank_gap(self) -> None:
        words = [("Bengaluru", 0, 90), ("Road", 90 + self.WIDE, 140)]
        assert respace_line("BengaluruRoad", words, [(90, 90 + self.WIDE)], self.ACW) == (
            "Bengaluru Road"
        )

    def test_narrow_gap_keeps_word_together(self) -> None:
        words = [("Benga", 0, 50), ("luru", 50 + self.NARROW, 90)]
        assert respace_line("Bengaluru", words, [(50, 50 + self.NARROW)], self.ACW) == "Bengaluru"

    def test_digit_to_letter_transition_across_boxes(self) -> None:
        words = [("INV-2026-0042", 0, 130), ("Ref", 131, 160)]  # 1 px apart, no wide blank
        assert respace_line("INV-2026-0042Ref", words, [(130, 131)], self.ACW) == (
            "INV-2026-0042 Ref"
        )

    def test_camel_case_transition_across_boxes(self) -> None:
        words = [("Grand", 0, 50), ("Total:", 50, 110)]
        assert respace_line("GrandTotal:", words, [], self.ACW) == "Grand Total:"

    def test_overlapping_boxes_do_not_trigger_transition(self) -> None:
        words = [("29ABCDE1234", 0, 112), ("F1Z5", 110, 150)]
        assert respace_line("29ABCDE1234F1Z5", words, [], self.ACW) == "29ABCDE1234F1Z5"

    def test_merged_word_box_split_at_interior_blank(self) -> None:
        # One recognised word box "CITYCARE" with a word-sized blank run inside it.
        words = [("CITYCARE", 0, 104)]
        assert respace_line("CITYCARE", words, [(48, 56)], self.ACW) == "CITY CARE"
        # ...but not at a blank narrower than INTRA_WORD_SPACE_RATIO (a/l side bearings).
        assert respace_line("Total", [("Total", 0, 50)], [(35, 39)], self.ACW) == "Total"

    def test_alphanumeric_code_not_cut_inside_one_box(self) -> None:
        # ~0.41 char widths after the flat-sided E: wider than 0.35, still not a space.
        words = [("29ABCDE1234F1Z5", 0, 150)]
        runs = [(76.0, 80.1)]
        assert respace_line("29ABCDE1234F1Z5", words, runs, self.ACW) == "29ABCDE1234F1Z5"

    def test_split_snaps_to_boundary_after_punctuation(self) -> None:
        words = [("Rs.11,430.60", 0, 110)]
        assert respace_line("Rs.11,430.60", words, [(26, 34)], self.ACW) == "Rs. 11,430.60"

    def test_numbers_and_punctuation_never_split(self) -> None:
        words = [("11,430.60", 0, 90)]
        runs = [(12, 20), (28, 36)]  # wide "1" side bearings / gap after the comma
        assert respace_line("11,430.60", words, runs, self.ACW) == "11,430.60"
        words = [("No", 0, 20), (":", 20 + self.WIDE, 30 + self.WIDE)]
        assert respace_line("No:", words, [(20, 20 + self.WIDE)], self.ACW) == "No:"

    def test_recogniser_spaces_are_kept(self) -> None:
        words = [("Ref", 0, 30), ("fixed", 30, 80)]  # touching boxes, but OCR printed a space
        assert respace_line("Ref fixed", words, [], self.ACW) == "Ref fixed"

    def test_disagreeing_word_boxes_leave_text_alone(self) -> None:
        words = [("Rof", 0, 30), ("fixed", 40, 80)]
        assert respace_line("Reffixed", words, [(30, 40)], self.ACW) == "Reffixed"

    def test_currency_prefix_split_with_zero_gap_and_merged_boxes(self) -> None:
        # JPEG blur closed the gap: one box, no blank runs, nothing for the gap rules to use.
        words = [("TotalRs.", 0, 75), ("1,450.00", 82, 160)]
        assert respace_line("TotalRs. 1,450.00", words, [], self.ACW) == "Total Rs. 1,450.00"

    @pytest.mark.parametrize(
        ("merged", "expected"),
        [
            ("SubtotalINR 980.00", "Subtotal INR 980.00"),
            ("AmountUSD 12.50", "Amount USD 12.50"),
            ("Total₹1,450.00", "Total ₹1,450.00"),
            ("Grand Total:Rs. 11,430.60", "Grand Total: Rs. 11,430.60"),  # colon join
            ("Amount:INR 980.00", "Amount: INR 980.00"),
            ("Paid:₹500.00", "Paid: ₹500.00"),
            ("Time 10:30 Ref:USDA", "Time 10:30 Ref:USDA"),  # colon, but no currency prefix
            ("Labour 3 Hrs 400.00", "Labour 3 Hrs 400.00"),  # no capital prefix: untouched
            ("USDA INRush Rs.", "USDA INRush Rs."),  # prefix letters inside a word
            ("Total Rs. 1,450.00", "Total Rs. 1,450.00"),  # already spaced: no double space
        ],
    )
    def test_currency_prefix_split_cases(self, merged: str, expected: str) -> None:
        words = [(w, 10.0 * i, 10.0 * i + 9) for i, w in enumerate(merged.split())]
        assert respace_line(merged, words, [], self.ACW) == expected


# ======================================================================================
# 2. Deterministic extraction (no database)
# ======================================================================================


class TestDeterministicExtractor:
    def test_header_roles(self) -> None:
        assert parse_header_roles("S.No Description Qty Rate Amount") == [
            "serial", "qty", "price", "total",
        ]
        assert parse_header_roles("Item Qty MRP GST% GST Amt Net Amount") == [
            "qty", "price", "tax_rate", "tax_amount", "total",
        ]
        assert parse_header_roles("Invoice No: 42 Date: 15/12/2026") is None

    def test_full_digital_bill(self) -> None:
        pdf = make_bill_pdf(nonce="fixed")
        doc = pymupdf.open(stream=pdf, filetype="pdf")
        doc.close()
        path = Path(settings.UPLOAD_DIR) / f"unit-{uuid.uuid4().hex}.pdf"
        path.write_bytes(pdf)
        try:
            _, blocks = extract_document_blocks(path)
        finally:
            path.unlink()
        result = extract_deterministic(blocks)
        assert result.vendor_name == "CITY CARE MULTISPECIALITY HOSPITAL"
        assert result.invoice_number == "INV-2026-0042"
        assert result.invoice_date is not None and result.invoice_date.isoformat() == "2026-12-15"
        assert result.admission_days == 3
        assert result.currency == "INR"
        assert result.stated_grand_total == GRAND_TOTAL
        assert len(result.items) == 5
        first = result.items[0]
        assert first.raw_description == "Augmentin 625 Duo"  # serial number stripped
        assert (first.quantity, first.unit_price, first.line_total) == (
            Decimal("10.000"), Decimal("30.00"), Decimal("300.00"),
        )
        assert all(item.bbox is not None for item in result.items)

    def test_split_ocr_segments_and_tax_columns(self) -> None:
        blocks = [
            block(1, "Description", 0.05, 0.10, 0.25, 0.12),
            block(2, "Qty", 0.50, 0.10, 0.55, 0.12),
            block(3, "Rate", 0.60, 0.10, 0.66, 0.12),
            block(4, "GST%", 0.70, 0.10, 0.76, 0.12),
            block(5, "Amount", 0.80, 0.10, 0.90, 0.12),
            block(6, "Lantus Cartridge", 0.05, 0.15, 0.30, 0.17),
            block(7, "1", 0.51, 0.151, 0.53, 0.169),
            block(8, "590.00", 0.60, 0.15, 0.67, 0.17),
            block(9, "18%", 0.70, 0.152, 0.74, 0.168),
            block(10, "₹696.20", 0.80, 0.15, 0.89, 0.17),
            block(11, "Net Payable 696.20", 0.60, 0.25, 0.90, 0.27),
        ]
        rows = group_rows(blocks)
        assert [r.block_ids for r in rows][:2] == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]]
        result = extract_deterministic(blocks)
        item = result.items[0]
        assert item.tax_rate_applied == Decimal("18.00")
        assert item.line_total == Decimal("696.20")
        assert item.bbox == BoundingBox(x1=0.05, y1=0.15, x2=0.89, y2=0.17)  # union of 6..10
        assert result.stated_grand_total == Decimal("696.20")

    def test_no_items_raises(self) -> None:
        with pytest.raises(ExtractionError, match="No billable line items"):
            extract_deterministic([block(1, "Discharge summary only", 0.1, 0.1, 0.5, 0.12)])

    def test_prompt_format(self) -> None:
        line = block(7, "Dolo 650 15 2.04 30.60", 0.1, 0.2, 0.9, 0.22)
        assert format_blocks_for_prompt([line]) == (
            "=== Page 1 ===\n[B7 | P1 | (0.100,0.200,0.900,0.220)] Dolo 650 15 2.04 30.60"
        )


# ======================================================================================
# 3. Claude extractor with an injected fake client (no network)
# ======================================================================================


class FakeMessages:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        payload = self.payloads.pop(0)
        return SimpleNamespace(
            stop_reason="tool_use",
            content=[
                SimpleNamespace(
                    type="tool_use", id=f"toolu_{len(self.calls)}", name=TOOL_NAME, input=payload
                )
            ],
        )


class FakeClient:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.messages = FakeMessages(payloads)


LLM_BLOCKS = [
    block(1, "Augmentin 625 Duo", 0.05, 0.20, 0.30, 0.22),
    block(2, "10   30.00   300.00", 0.50, 0.20, 0.90, 0.22),
    block(3, "Grand Total 300.00", 0.60, 0.40, 0.90, 0.42),
]


def llm_payload(**item_overrides: Any) -> dict[str, Any]:
    item = {
        "line_number": 1, "page_number": 1, "source_block_ids": [1, 2],
        "raw_description": "Augmentin 625 Duo", "quantity": "10", "unit_price": "30.00",
        "tax_rate_applied": None, "tax_amount": None, "line_total": "300.00",
        # Models must not supply geometry; if one does, it is ignored.
        "bbox": [0.0, 0.0, 1.0, 1.0],
    }
    item.update(item_overrides)
    return {
        "vendor_name": "City Care", "invoice_number": "INV-1", "invoice_date": "15/12/2026",
        "currency": "INR", "admission_days": None, "stated_grand_total": "300.00",
        "items": [item],
    }


class TestClaudeExtractor:
    async def test_retry_feeds_back_validation_error(self) -> None:
        client = FakeClient([llm_payload(quantity="ten boxes"), llm_payload()])
        result = await extract_structured_bill(LLM_BLOCKS, client=client, use_llm=True)

        calls = client.messages.calls
        assert len(calls) == 2
        assert calls[0]["model"] == settings.CLAUDE_MODEL
        assert calls[0]["tool_choice"] == {"type": "tool", "name": TOOL_NAME}
        assert calls[0]["tools"][0]["name"] == TOOL_NAME
        assert "[B1 | P1 | (0.050,0.200,0.300,0.220)] Augmentin 625 Duo" in (
            calls[0]["messages"][0]["content"]
        )
        feedback = calls[1]["messages"][-1]["content"][0]
        assert feedback["type"] == "tool_result"
        assert feedback["tool_use_id"] == "toolu_1"
        assert feedback["is_error"] is True
        assert "quantity" in feedback["content"]

        item = result.items[0]
        assert item.bbox == BoundingBox(x1=0.05, y1=0.2, x2=0.9, y2=0.22)  # union of B1+B2
        assert (item.quantity, item.unit_price) == (Decimal("10.000"), Decimal("30.00"))
        assert result.stated_grand_total == Decimal("300.00")

    async def test_three_invalid_attempts_raise(self) -> None:
        client = FakeClient([llm_payload(line_total="n/a")] * 3)
        with pytest.raises(ExtractionError, match="after 3 attempts"):
            await extract_structured_bill(LLM_BLOCKS, client=client, use_llm=True)
        assert len(client.messages.calls) == 3

    async def test_unknown_block_ids_are_rejected_and_retried(self) -> None:
        client = FakeClient([llm_payload(source_block_ids=[99]), llm_payload()])
        await extract_structured_bill(LLM_BLOCKS, client=client, use_llm=True)
        feedback = client.messages.calls[1]["messages"][-1]["content"][0]["content"]
        assert "[99]" in feedback

    async def test_json_numbers_become_exact_decimals(self) -> None:
        client = FakeClient([llm_payload(quantity=10, unit_price=30.1, line_total=301)])
        result = await extract_structured_bill(LLM_BLOCKS, client=client, use_llm=True)
        assert result.items[0].unit_price == Decimal("30.10")
        assert result.items[0].line_total == Decimal("301.00")

    async def test_missing_unit_price_is_spread_from_total(self) -> None:
        client = FakeClient([llm_payload(unit_price=None, quantity="4", line_total="10.00")])
        result = await extract_structured_bill(LLM_BLOCKS, client=client, use_llm=True)
        assert result.items[0].unit_price == Decimal("2.50")


def test_worker_settings() -> None:
    assert WorkerSettings.functions == [process_audit_job]
    assert WorkerSettings.max_jobs == 4
    assert WorkerSettings.job_timeout == 180


# ======================================================================================
# 4. Live API + worker + SSE (PostgreSQL + Redis)
# ======================================================================================


class RecordingQueue:
    """Stands in for the ARQ pool: records enqueues so tests can run the task inline."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any:
        self.jobs.append((function, args, kwargs))
        return SimpleNamespace(job_id=kwargs.get("_job_id"))

    async def ping(self) -> bool:
        return True


async def _infra_problem() -> str | None:
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            if await conn.scalar(text("SELECT to_regclass('public.audit_jobs')")) is None:
                return "schema missing (run `alembic upgrade head`)"
    except Exception as exc:
        return f"PostgreSQL unreachable: {exc}"
    finally:
        await engine.dispose()
    redis = Redis.from_url(settings.REDIS_URL)
    try:
        await redis.ping()
    except Exception as exc:
        return f"Redis unreachable: {exc}"
    finally:
        await redis.aclose()
    return None


async def _seed() -> None:
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await seed_reference_data(session)
            await session.commit()
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def live_infra() -> Iterator[None]:
    problem = asyncio.run(_infra_problem())
    if problem is not None:
        pytest.skip(problem)
    asyncio.run(_seed())
    yield


@pytest.fixture
async def queue() -> RecordingQueue:
    return RecordingQueue()


@pytest.fixture
async def client(live_infra: None, queue: RecordingQueue) -> AsyncIterator[AsyncClient]:
    app.state.arq_pool = queue
    created: list[str] = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        http.created_jobs = created  # type: ignore[attr-defined]
        yield http
        for job_id in created:
            await http.delete(f"/api/v1/jobs/{job_id}")
    app.state.arq_pool = None


@pytest.fixture
async def redis_client(live_infra: None) -> AsyncIterator[Redis]:
    redis = Redis.from_url(settings.REDIS_URL)
    yield redis
    await redis.aclose()


async def upload(http: AsyncClient, data: bytes, name: str = "bill.pdf",
                 **form: Any) -> Any:
    response = await http.post(
        "/api/v1/jobs/upload",
        files={"file": (name, data, "application/octet-stream")},
        data={k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in form.items()},
    )
    if response.status_code in (200, 202):
        job_id = response.json()["job_id"]
        if job_id not in http.created_jobs:  # type: ignore[attr-defined]
            http.created_jobs.append(job_id)  # type: ignore[attr-defined]
    return response


def sse_events(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(chunk.removeprefix("data: "))
        for chunk in body.split("\n\n")
        if chunk.startswith("data: ")
    ]


@pytest.mark.live_db
class TestApiEndToEnd:
    async def test_health(self, client: AsyncClient) -> None:
        body = (await client.get("/api/v1/health")).json()
        assert body["database"] is True
        assert body["redis"] is True
        assert body["extraction_mode"] == "deterministic"

    async def test_disguised_text_file_rejected(
        self, client: AsyncClient, queue: RecordingQueue
    ) -> None:
        response = await upload(client, b"just some text, honestly not a PDF", "bill.pdf")
        assert response.status_code == 400
        assert "PDF, PNG, JPEG or WEBP" in response.json()["detail"]
        corrupt = await upload(client, b"%PDF-1.7\nnot really", "bill.pdf")
        assert corrupt.status_code == 400
        assert queue.jobs == []

    async def test_oversized_upload_rejected(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 1)
        response = await upload(client, b"%PDF-1.7\n" + b"0" * (1024 * 1024 + 10))
        assert response.status_code == 413
        leftovers = [p for p in Path(settings.UPLOAD_DIR).iterdir() if p.name.startswith(".")]
        assert leftovers == []

    async def test_full_pipeline(
        self, client: AsyncClient, queue: RecordingQueue, redis_client: Redis
    ) -> None:
        pdf = make_bill_pdf()
        accepted = await upload(client, pdf, "City Care bill (Dec).pdf")
        assert accepted.status_code == 202
        body = accepted.json()
        assert body["status"] == "QUEUED" and body["cached"] is False
        job_id = body["job_id"]
        assert queue.jobs == [("process_audit_job", (job_id,), {"_job_id": f"audit:{job_id}"})]
        stored = list(Path(settings.UPLOAD_DIR).glob(f"{job_id}_*"))
        assert len(stored) == 1 and stored[0].read_bytes() == pdf
        assert stored[0].name == f"{job_id}_City_Care_bill_Dec.pdf"

        outcome = await process_audit_job({"redis": redis_client}, job_id)
        assert outcome["status"] == "COMPLETED", outcome

        report = (await client.get(f"/api/v1/jobs/{job_id}")).json()
        assert report["status"] == "COMPLETED"
        assert report["vendor_name"] == "CITY CARE MULTISPECIALITY HOSPITAL"
        assert report["admission_days"] == 3
        assert report["total_pages"] == 1
        assert report["file_mime_type"] == "application/pdf"
        assert Decimal(report["stated_grand_total"]) == GRAND_TOTAL
        assert Decimal(report["total_billed"]) == GRAND_TOTAL
        assert Decimal(report["total_overcharge"]) == Decimal("246.00")  # 96 + 150
        assert Decimal(report["total_verified_fair"]) == Decimal("11184.60")

        codes = {f["rule_code"] for f in report["findings"]}
        assert {"PRICE_CEILING_EXCEEDED", "DUPLICATE_CHARGE"} <= codes
        ceiling = next(f for f in report["findings"] if f["rule_code"] == "PRICE_CEILING_EXCEEDED")
        assert ceiling["line_number"] == 1
        assert Decimal(ceiling["overcharge_delta"]) == Decimal("96.00")
        duplicate = next(f for f in report["findings"] if f["rule_code"] == "DUPLICATE_CHARGE")
        assert duplicate["line_number"] == 4

        items = report["line_items"]
        assert [i["raw_description"] for i in items] == [r[1] for r in BILL_ROWS]
        assert items[0]["reference"]["sku_code"] == "PH-AMOXCLAV-625-TAB"
        assert items[3]["reference"]["sku_code"] == "DX-CBC"
        for item in items:
            bbox = item["bbox"]
            assert bbox is not None
            assert 0.0 <= bbox["x1"] < bbox["x2"] <= 1.0
            assert 0.0 <= bbox["y1"] < bbox["y2"] <= 1.0

        verdicts = {v["line_number"]: v for v in report["line_verdicts"]}
        assert verdicts[1]["status"] == "CRITICAL"
        assert verdicts[2]["status"] == "VERIFIED"
        assert verdicts[4]["status"] == "CRITICAL"
        assert Decimal(verdicts[1]["fair_line_total"]) == Decimal("204.00")
        assert report["summary"]["matched_line_items"] == 5

        page = await client.get(f"/api/v1/jobs/{job_id}/pages/1")
        assert page.status_code == 200
        assert page.headers["content-type"] == "image/png"
        assert page.content.startswith(PNG_MAGIC)
        assert (await client.get(f"/api/v1/jobs/{job_id}/pages/2")).status_code == 404

        original = await client.get(f"/api/v1/jobs/{job_id}/file")
        assert original.status_code == 200
        assert original.headers["content-type"] == "application/pdf"
        assert original.content == pdf

        again = await upload(client, pdf, "renamed.pdf")
        assert again.status_code == 200
        assert again.json()["cached"] is True
        assert again.json()["job_id"] == job_id
        assert len(queue.jobs) == 1  # nothing re-queued

        other_stay = await upload(client, pdf, admission_days=5)
        assert other_stay.status_code == 202 and other_stay.json()["job_id"] != job_id
        forced = await upload(client, pdf, force=True)
        assert forced.status_code == 202 and forced.json()["job_id"] != job_id

        events = await asyncio.wait_for(client.get(f"/api/v1/jobs/{job_id}/events"), timeout=5)
        assert events.status_code == 200
        assert events.headers["content-type"].startswith("text/event-stream")
        assert events.headers["cache-control"] == "no-cache"
        replay = sse_events(events.text)
        assert [(e["status"], e["progress_pct"]) for e in replay] == [("COMPLETED", 100)]

        listed = (await client.get("/api/v1/jobs")).json()
        assert job_id in [j["job_id"] for j in listed]
        assert len(listed) <= 25

        deleted = await client.delete(f"/api/v1/jobs/{job_id}")
        assert deleted.status_code == 204
        assert (await client.get(f"/api/v1/jobs/{job_id}")).status_code == 404
        assert not stored[0].exists()

    async def test_scanned_image_pipeline(
        self, client: AsyncClient, redis_client: Redis
    ) -> None:
        scan = tilted_scan_jpeg(make_bill_pdf())
        job_id = (await upload(client, scan, "scan.jpg")).json()["job_id"]
        outcome = await process_audit_job({"redis": redis_client}, job_id)
        assert outcome["status"] == "COMPLETED", outcome
        report = (await client.get(f"/api/v1/jobs/{job_id}")).json()
        assert report["file_mime_type"] == "image/jpeg"
        assert Decimal(report["total_overcharge"]) == Decimal("246.00")
        assert all(item["bbox"] is not None for item in report["line_items"])
        page = await client.get(f"/api/v1/jobs/{job_id}/pages/1")
        assert page.content.startswith(PNG_MAGIC)

    async def test_live_sse_stream_follows_pubsub(
        self, client: AsyncClient, redis_client: Redis
    ) -> None:
        job_id = (await upload(client, make_bill_pdf())).json()["job_id"]
        stream = asyncio.create_task(client.get(f"/api/v1/jobs/{job_id}/events"))
        for _ in range(50):
            if stream.done():
                break
            for stage, status, pct in (("OCR_EXTRACTION", "PROCESSING", 15),
                                       ("COMPLETED", "COMPLETED", 100)):
                await redis_client.publish(job_channel(job_id), json.dumps({
                    "job_id": job_id, "status": status, "current_stage": stage,
                    "progress_pct": pct, "emitted_at": "2026-12-15T10:00:00Z",
                }))
            await asyncio.sleep(0.2)
        response = await asyncio.wait_for(stream, timeout=10)
        events = sse_events(response.text)
        assert events[0]["status"] == "QUEUED"  # snapshot from the database
        assert events[-1]["status"] == "COMPLETED"  # delivered over Redis Pub/Sub

    async def test_failed_job_is_recorded_and_replayed(
        self, client: AsyncClient, redis_client: Redis
    ) -> None:
        job_id = (await upload(client, make_letter_pdf())).json()["job_id"]
        outcome = await process_audit_job({"redis": redis_client}, job_id)
        assert outcome["status"] == "FAILED"
        report = (await client.get(f"/api/v1/jobs/{job_id}")).json()
        assert report["status"] == "FAILED"
        assert "No billable line items" in report["error_message"]
        assert report["line_items"] == [] and report["line_verdicts"] == []
        replay = sse_events((await client.get(f"/api/v1/jobs/{job_id}/events")).text)
        assert replay[0]["status"] == "FAILED"
        assert "No billable line items" in replay[0]["error_message"]

    async def test_reprocessing_is_idempotent(
        self, client: AsyncClient, redis_client: Redis
    ) -> None:
        job_id = (await upload(client, make_bill_pdf())).json()["job_id"]
        for _ in range(2):
            outcome = await process_audit_job({"redis": redis_client}, job_id)
            assert outcome["status"] == "COMPLETED"
        report = (await client.get(f"/api/v1/jobs/{job_id}")).json()
        assert len(report["line_items"]) == 5
        assert len([f for f in report["findings"] if f["rule_code"] == "DUPLICATE_CHARGE"]) == 1

    async def test_unknown_job_404s(self, client: AsyncClient) -> None:
        missing = uuid.uuid4()
        for path in ("", "/events", "/pages/1", "/file"):
            assert (await client.get(f"/api/v1/jobs/{missing}{path}")).status_code == 404
        assert (await client.delete(f"/api/v1/jobs/{missing}")).status_code == 404
        gone = await process_audit_job({}, str(missing))
        assert gone["status"] == "MISSING"
