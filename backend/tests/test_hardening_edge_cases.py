"""Production hardening: hostile, malformed and edge-case inputs across every layer.

Pure tests run anywhere. Tests marked `live_db` need the docker-compose PostgreSQL + Redis
and skip without them (they reuse the fixtures of `test_step4_pipeline`).
"""

from __future__ import annotations

import io
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from app.api import routes_jobs
from app.api.routes_jobs import display_filename, safe_filename
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.forensics.engine import ForensicsEngine
from app.forensics.rules import check_duplicate_charges, check_tax_slabs, statutory_tax_rate
from app.main import app
from app.models.forensics import AuditJob, JobStatus
from app.schemas.contracts import (
    AuditReportResponse,
    BoundingBox,
    parse_invoice_date,
    parse_money,
)
from app.services.dataset_ingestor import IngestError, parse_reference_csv
from app.services.dispute_generator import build_dispute_letter
from app.services.entity_resolver import _finite_similarity, prepare_query
from app.services.llm_extractor import (
    NO_ITEMS_MESSAGE,
    TOOL_NAME,
    ExtractionError,
    extract_deterministic,
    extract_structured_bill,
    sanitize_bill_payload,
)
from app.services.ocr_pipeline import (
    MAX_PAGES,
    PASSWORD_PROTECTED_MESSAGE,
    DocumentError,
    OcrTextBlock,
    _open_image,
    extract_document_blocks,
    inspect_document,
    render_page_png,
    sniff_mime,
)
from app.services.text_normalizer import (
    dosages_conflict,
    extract_dosage_tokens,
    extract_pack_multiplier,
)
from app.worker.tasks import user_error_message
from tests.test_step3_forensics import AMOXCLAV, assert_conserved, line, ref
from tests.test_step4_pipeline import RecordingQueue, live_infra, make_bill_pdf, upload

__all__ = ["live_infra"]  # re-exported fixture (module-scoped, from test_step4_pipeline)

D = Decimal


# ======================================================================================
# Builders
# ======================================================================================


class Blocks:
    """Positioned OCR blocks for parser tests: one block per printed cell."""

    def __init__(self) -> None:
        self.items: list[OcrTextBlock] = []

    def add(self, text: str, x1: float, y: float, x2: float, h: float = 0.018) -> Blocks:
        self.items.append(
            OcrTextBlock(
                block_id=len(self.items) + 1, page_number=1, text=text,
                bbox=BoundingBox(x1=x1, y1=y, x2=x2, y2=y + h), confidence=D("0.99"),
            )
        )
        return self


def online_pharmacy_blocks() -> list[OcrTextBlock]:
    """An online-pharmacy invoice screenshot: MRP/discount columns, savings and coupon rows,
    an IGST breakup table and a final 'Total Invoice Amount' (the PharmEasy-style layout)."""
    b = Blocks()
    b.add("https://www.example-pharmacy.in/orders/1234567", 0.05, 0.01, 0.60)
    b.add("Acme Online Pharmacy Pvt Ltd", 0.05, 0.06, 0.45)
    b.add("Invoice No: INV-2026-0042", 0.05, 0.10, 0.40)
    b.add("Invoice Date: 10/10/2025", 0.60, 0.10, 0.90)
    for text, x1, x2 in (("ITEM", 0.05, 0.10), ("MRP", 0.40, 0.45), ("DISC", 0.50, 0.55),
                         ("UNIT PRICE", 0.58, 0.68), ("GST%", 0.70, 0.74), ("QTY", 0.78, 0.81),
                         ("AMOUNT", 0.86, 0.94)):
        b.add(text, x1, 0.30, x2)
    for text, x1, x2 in (("LANTUS 100IU CARTRIDGE OF", 0.05, 0.35), ("3612.7", 0.40, 0.46),
                         ("15%", 0.50, 0.54), ("3070.8", 0.59, 0.66), ("5", 0.71, 0.73),
                         ("1", 0.79, 0.80), ("3070.8", 0.87, 0.94)):
        b.add(text, x1, 0.34, x2)
    b.add("5 X 3ML", 0.05, 0.37, 0.15)  # the wrapped end of the item name
    for y, label, amount in ((0.45, "MRP Total", "3612.7"), (0.48, "Savings @15%", "-541.9"),
                             (0.51, "Subtotal", "3070.8"), (0.54, "Coupon", "-180.55")):
        b.add(label, 0.55, y, 0.67).add(amount, 0.87, y, 0.94)
    b.add("Taxable Amt", 0.30, 0.58, 0.42).add("IGST %", 0.55, 0.58, 0.62)
    b.add("IGST Amt", 0.70, 0.58, 0.80)
    b.add("2752.62", 0.30, 0.61, 0.40).add("5", 0.56, 0.61, 0.58).add("137.63", 0.70, 0.61, 0.78)
    b.add("Total Invoice Amount", 0.55, 0.66, 0.75).add("2890.25", 0.87, 0.66, 0.94)
    b.add("Amount in words: Two thousand eight hundred ninety", 0.05, 0.70, 0.70)
    b.add("DL No: 20B/123/2024  GSTIN 27ABCDE1234F1Z5", 0.05, 0.80, 0.70)
    b.add("Page 1 of 1", 0.45, 0.95, 0.55)
    return b.items


def gst_pharmacy_blocks() -> list[OcrTextBlock]:
    """A chemist's GST invoice: CGST + SGST columns, a missing discount cell, an amount that
    wraps onto the next row ("144.4" / "9"), a free zero-quantity line and a round-off."""
    b = Blocks()
    b.add("City Medicals", 0.05, 0.05, 0.30)
    for text, x1, x2 in (("S.No", 0.02, 0.06), ("Item", 0.08, 0.12), ("HSN", 0.30, 0.34),
                         ("Qty", 0.38, 0.41), ("MRP", 0.44, 0.48), ("Disc%", 0.51, 0.56),
                         ("CGST%", 0.58, 0.63), ("CGST Amt", 0.65, 0.71), ("SGST%", 0.73, 0.78),
                         ("SGST Amt", 0.80, 0.86), ("Amount", 0.89, 0.95)):
        b.add(text, x1, 0.30, x2)
    row1 = (("1", 0.02, 0.03), ("DOLO 650 TAB 1x15", 0.08, 0.26), ("3004", 0.30, 0.34),
            ("2", 0.39, 0.40), ("33.60", 0.44, 0.48), ("0", 0.52, 0.53), ("2.5", 0.59, 0.61),
            ("1.60", 0.66, 0.69), ("2.5", 0.74, 0.76), ("1.60", 0.81, 0.84),
            ("67.20", 0.90, 0.95))
    for text, x1, x2 in row1:
        b.add(text, x1, 0.34, x2)
    row2 = (("2", 0.02, 0.03), ("AUGMENTIN 625 DUO", 0.08, 0.26), ("3004", 0.30, 0.34),
            ("1", 0.39, 0.40), ("144.49", 0.44, 0.48), ("2.5", 0.59, 0.61), ("3.44", 0.66, 0.69),
            ("2.5", 0.74, 0.76), ("3.44", 0.81, 0.84), ("144.4", 0.90, 0.95))
    for text, x1, x2 in row2:
        b.add(text, x1, 0.38, x2)
    b.add("9", 0.91, 0.40, 0.92)
    for text, x1, x2 in (("3", 0.02, 0.03), ("ORS SACHET (FREE)", 0.08, 0.26),
                         ("3004", 0.30, 0.34), ("0", 0.39, 0.40), ("20.00", 0.44, 0.48),
                         ("0.00", 0.90, 0.95)):
        b.add(text, x1, 0.43, x2)
    b.add("Round Off", 0.70, 0.50, 0.80).add("0.31", 0.90, 0.50, 0.95)
    b.add("Net Payable", 0.70, 0.53, 0.80).add("212.00", 0.90, 0.53, 0.95)
    return b.items


def split_letter_invoice_blocks() -> list[OcrTextBlock]:
    """A real-world OCR read of an online-pharmacy screenshot: letters split inside words
    ("I T EM", "AMOUN T", "S ubtotal"), two-line "PRICE / UNIT" header, slightly overlapping
    header boxes, a second row carrying the wrapped name, maker, batch and a discount digit,
    a tax table sharing rows with the totals, browser chrome on top and the shop's name only
    in the signature line."""
    b = Blocks()
    b.add("Tax Invoice Invoice no. : C046-21-02096032", 0.30, 0.06, 0.95)
    b.add("ch 0 ↑ Upload Projects o Sign", 0.05, 0.14, 0.60)
    b.add("1st Floor, Plot Number - 17, Udyog Vihar Phase -4, Gurgaon - 122001", 0.05, 0.24, 0.9)
    b.add("GSTIN 06AATFB6476A1ZC", 0.05, 0.32, 0.40)
    header = (("#", 0.043, 0.066), ("I T EM NAME", 0.07, 0.184), ("MFR/MK T", 0.229, 0.327),
              ("HSN", 0.347, 0.399), ("BATC H", 0.409, 0.481), ("EXP", 0.48, 0.53),
              ("MRP", 0.539, 0.594), ("DIS", 0.611, 0.654), ("PRICE", 0.67, 0.741),
              ("UNI T", 0.677, 0.733), ("GST%", 0.741, 0.816), ("QTY", 0.809, 0.862),
              ("AMOUN T", 0.87, 0.957))
    for text, x1, x2 in header:
        b.add(text, x1, 0.408, x2)
    for text, x1, x2 in (("L AN T US 100I U", 0.071, 0.209), ("30043 0F882", 0.343, 0.469),
                         ("10/23", 0.484, 0.541), ("722.54 144.4 614.16", 0.535, 0.742),
                         ("5", 0.766, 0.787), ("5", 0.827, 0.849), ("2890.25", 0.874, 0.953)):
        b.add(text, x1, 0.450, x2)
    for text, x1, x2 in (("1", 0.045, 0.066), ("CAR T RIDGE OF", 0.071, 0.221),
                         ("SANOFI", 0.226, 0.307), ("110", 0.347, 0.388), ("AHA", 0.405, 0.456),
                         ("6", 0.629, 0.65)):
        b.add(text, x1, 0.469, x2)
    b.add("Taxable Amt IGST % IGST Amt", 0.05, 0.517, 0.45).add("MRP Total", 0.60, 0.517, 0.72)
    b.add("3612.7", 0.87, 0.517, 0.95)
    b.add("2752.62 5 137.63", 0.05, 0.539, 0.45).add("Savings @ 15%", 0.60, 0.539, 0.75)
    b.add("-541.9", 0.87, 0.539, 0.95)
    b.add("2752.62 137.63", 0.05, 0.559, 0.45).add("S ubtotal", 0.60, 0.559, 0.70)
    b.add("3070.8", 0.87, 0.559, 0.95)
    b.add("Coupon Savings", 0.60, 0.584, 0.75).add("-180.55", 0.87, 0.584, 0.95)
    b.add("Total Invoice Amount", 0.60, 0.696, 0.80).add("2890.25", 0.87, 0.696, 0.95)
    b.add("For Good Health Pharmacy Udyog Authorized Signature", 0.30, 0.826, 0.95)
    b.add("Original for recipient Duplicate for transporter", 0.05, 0.952, 0.80)
    return b.items


def text_pdf(path: Path, lines: list[str], *, pages: int = 1, **save: Any) -> Path:
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page(width=595, height=842)
        for i, text in enumerate(lines):
            page.insert_text((40, 60 + 18 * i), text, fontsize=11)
    doc.save(path, **save)
    doc.close()
    return path


# ======================================================================================
# 1. Money and date parsing
# ======================================================================================


class TestParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("₹1,25,000.50", "125000.50"),
            ("Rs. 400/-", "400.00"),
            ("?1,250.00", "1250.00"),  # OCR reads ₹ as ?
            ("(180.55)", "-180.55"),
            ("180.55 Cr", "-180.55"),
            ("180.55-", "-180.55"),
            ("100 . 50", "100.50"),
            ("INR 2,890.25", "2890.25"),
            ("$12.5", "12.50"),
            ("0", "0.00"),
        ],
    )
    def test_parse_money(self, raw: str, expected: str) -> None:
        assert parse_money(raw) == D(expected)

    @pytest.mark.parametrize(
        "raw", ["NaN", "nan", "Infinity", "-inf", "N/A", "abc", "", None, "99999999999.99", "1e400"]
    )
    def test_parse_money_rejects_garbage_without_raising(self, raw: Any) -> None:
        assert parse_money(raw) is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("12/08/2021", date(2021, 8, 12)),  # day first
            ("12-08-21", date(2021, 8, 12)),
            ("Aug 12, 2021", date(2021, 8, 12)),
            ("2021-08-12", date(2021, 8, 12)),
            ("12/08/2021 10:30 AM", date(2021, 8, 12)),
            ("31/02/2026", None),  # impossible date
            ("01/01/1800", None),  # implausible year
            ("garbage", None),
            (None, None),
        ],
    )
    def test_parse_invoice_date(self, raw: Any, expected: date | None) -> None:
        assert parse_invoice_date(raw) == expected


# ======================================================================================
# 2. Intake and OCR
# ======================================================================================


class TestDocumentIntake:
    def test_zero_byte_file(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.pdf"
        empty.write_bytes(b"")
        assert sniff_mime(b"") is None
        with pytest.raises(DocumentError):
            inspect_document(empty)

    @pytest.mark.parametrize(
        "payload",
        [
            b"plain text pretending to be a bill",
            b"<html><body>bill</body></html>",
            b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            b"GIF89a\x01\x00\x01\x00\x00\x00\x00;",
        ],
    )
    def test_spoofed_files_are_rejected(self, tmp_path: Path, payload: bytes) -> None:
        spoof = tmp_path / "bill.pdf"
        spoof.write_bytes(payload)
        assert sniff_mime(payload[:16]) is None
        with pytest.raises(DocumentError):
            inspect_document(spoof)

    def test_uppercase_extension_is_read_by_content(self, tmp_path: Path) -> None:
        path = text_pdf(tmp_path / "BILL.PDF", ["Paracetamol 650 Tablet  2  4.00  8.00"])
        assert inspect_document(path).page_count == 1
        _, blocks = extract_document_blocks(path)
        assert any("Paracetamol" in b.text for b in blocks)

    def test_password_protected_pdf(self, tmp_path: Path) -> None:
        path = text_pdf(
            tmp_path / "locked.pdf", ["Secret bill"],
            encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="user", owner_pw="owner",
        )
        with pytest.raises(DocumentError, match="password-protected"):
            inspect_document(path)
        with pytest.raises(DocumentError) as excinfo:
            extract_document_blocks(path)
        assert str(excinfo.value) == PASSWORD_PROTECTED_MESSAGE

    def test_owner_password_only_pdf_opens(self, tmp_path: Path) -> None:
        path = text_pdf(
            tmp_path / "owner.pdf", ["Consultation Fee  1  500.00  500.00"],
            encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="", owner_pw="owner",
            permissions=pymupdf.PDF_PERM_PRINT,
        )
        _, blocks = extract_document_blocks(path)
        assert any("Consultation" in b.text for b in blocks)

    def test_rgba_png_is_composited_on_white(self, tmp_path: Path) -> None:
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))  # fully transparent *black*
        image.paste((0, 0, 0, 255), (10, 10, 20, 20))
        path = tmp_path / "receipt.png"
        image.save(path)
        rgb = _open_image(path)
        assert rgb.mode == "RGB"
        assert rgb.getpixel((50, 50)) == (255, 255, 255)  # background became paper white
        assert rgb.getpixel((15, 15)) == (0, 0, 0)  # ink stays ink

    def test_corrupt_jpeg(self, tmp_path: Path) -> None:
        path = tmp_path / "scan.jpg"
        path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
        with pytest.raises(DocumentError, match="could not be read"):
            _open_image(path)

    def test_rotated_page_boxes_match_the_rendered_page(self, tmp_path: Path) -> None:
        doc = pymupdf.open()
        page = doc.new_page(width=600, height=800)
        page.insert_text((40, 60), "TOPLEFT MARKER", fontsize=14)
        page.set_rotation(90)
        path = tmp_path / "rotated.pdf"
        doc.save(path)
        doc.close()
        _, blocks = extract_document_blocks(path)
        (marker,) = [b for b in blocks if "MARKER" in b.text]
        # Rotated 90° clockwise, the top-left corner is displayed top-right, written downwards.
        assert marker.bbox.x1 > 0.85 and marker.bbox.y1 < 0.15
        assert marker.bbox.height > marker.bbox.width
        png = Image.open(io.BytesIO(render_page_png(path, 1)))
        assert png.width > png.height  # the rendered page is landscape too

    def test_only_the_first_pages_are_read(self, tmp_path: Path) -> None:
        doc = pymupdf.open()
        filler = "Consultation charges for the outpatient visit billed per the hospital rate list"
        for number in range(1, MAX_PAGES + 3):  # >= 15 words a page: read from the text layer
            page = doc.new_page()
            page.insert_text((40, 60), f"Page marker {number}. {filler}", fontsize=9)
            page.insert_text((40, 80), filler, fontsize=9)
        path = tmp_path / "long.pdf"
        doc.save(path)
        doc.close()
        total, blocks = extract_document_blocks(path)
        assert total == MAX_PAGES + 2
        assert max(b.page_number for b in blocks) == MAX_PAGES

    def test_render_out_of_range_page(self, tmp_path: Path) -> None:
        path = text_pdf(tmp_path / "one.pdf", ["x"])
        with pytest.raises(DocumentError, match="out of range"):
            render_page_png(path, 2)

    @pytest.mark.parametrize(
        ("name", "stored", "shown"),
        [
            ("../../etc/passwd", "passwd", "passwd"),
            ("..\\..\\win.ini", "win.ini", "win.ini"),
            ('my "bill"\r\n.pdf', "my_bill.pdf", "my bill.pdf"),
            ("बिल.PDF", "document.pdf", "बिल.PDF"),
            (None, "document", "document"),
        ],
    )
    def test_filenames_are_sanitised(self, name: str | None, stored: str, shown: str) -> None:
        assert safe_filename(name) == stored
        assert display_filename(name) == shown

    def test_long_filename_keeps_its_extension(self) -> None:
        stored = safe_filename("a" * 400 + ".pdf")
        shown = display_filename("b" * 400 + ".pdf")
        assert len(stored) <= 120 and stored.endswith(".pdf")
        assert len(shown) <= 255 and shown.endswith(".pdf")


# ======================================================================================
# 3. Structured extraction
# ======================================================================================


class TestExtraction:
    def test_online_pharmacy_invoice(self) -> None:
        bill = extract_deterministic(online_pharmacy_blocks())
        assert len(bill.items) == 1  # MRP total, savings, coupon, tax table: none are items
        (item,) = bill.items
        assert item.raw_description == "LANTUS 100IU CARTRIDGE OF 5 X 3ML"
        assert item.quantity == D("1.000")
        assert item.unit_price == D("3070.80")  # UNIT PRICE column, not MRP
        assert item.tax_rate_applied == D("5.00")
        assert item.line_total == D("3070.80")
        assert bill.stated_grand_total == D("2890.25")  # not MRP Total, not Subtotal
        assert bill.invoice_date == date(2025, 10, 10)
        assert bill.vendor_name == "Acme Online Pharmacy Pvt Ltd"  # the URL is skipped
        assert item.bbox is not None and item.bbox.y2 > 0.37  # the wrapped name is boxed too

    def test_cgst_sgst_table_with_wrapped_cells(self) -> None:
        bill = extract_deterministic(gst_pharmacy_blocks())
        assert [i.raw_description for i in bill.items] == ["DOLO 650 TAB 1x15", "AUGMENTIN 625 DUO"]
        dolo, augmentin = bill.items
        assert dolo.tax_rate_applied == D("5.00")  # 2.5 + 2.5
        assert dolo.tax_amount == D("3.20")  # 1.60 + 1.60
        # The HSN code and the description's "625" are not quantities; the missing discount
        # cell does not shift the columns; the wrapped "144.4" + "9" is read as one amount.
        assert augmentin.quantity == D("1.000")
        assert augmentin.line_total == D("144.49")
        assert bill.stated_grand_total == D("212.00")

    def test_split_letter_screenshot_invoice(self) -> None:
        bill = extract_deterministic(split_letter_invoice_blocks())
        (item,) = bill.items  # the wrapped row, savings, coupon and tax rows are not items
        assert item.raw_description == "LANTUS 100I U CAR T RIDGE OF"  # no maker, HSN, batch
        assert item.quantity == D("5.000")
        assert item.unit_price == D("614.16")
        assert item.tax_rate_applied == D("5.00")
        assert item.line_total == D("2890.25")  # after the coupon: below qty x price
        assert bill.stated_grand_total == D("2890.25")
        assert bill.vendor_name == "Good Health Pharmacy Udyog"  # not "Upload Projects Sign"
        assert bill.invoice_number == "C046-21-02096032"

    def test_non_bill_text_gives_a_clean_message(self) -> None:
        b = Blocks()
        b.add("Dr. A. Sharma, MBBS", 0.05, 0.05, 0.40)
        b.add("Rx: Tab Paracetamol twice daily after food", 0.05, 0.20, 0.70)
        b.add("Review after 5 days", 0.05, 0.25, 0.40)
        with pytest.raises(ExtractionError) as excinfo:
            extract_deterministic(b.items)
        assert str(excinfo.value) == NO_ITEMS_MESSAGE

    async def test_no_text_at_all(self) -> None:
        with pytest.raises(ExtractionError, match="No readable text"):
            await extract_structured_bill([])

    def test_sanitizer_drops_credits_and_free_lines_and_clamps(self) -> None:
        cleaned = sanitize_bill_payload(
            {
                "vendor_name": "V" * 300 + "\x00",
                "invoice_number": "INV\n42",
                "invoice_date": "31/02/2026",
                "currency": "Rs.",
                "admission_days": "999",
                "stated_grand_total": "NaN",
                "items": [
                    {"line_number": 7, "raw_description": "Coupon", "line_total": "-180.55"},
                    {"line_number": 3, "raw_description": "Syrup\x07 100ml", "quantity": "0.5",
                     "unit_price": "120", "line_total": "60.00",
                     "bbox": {"x1": 0.9, "y1": 0.1, "x2": float("nan"), "y2": 0.2}},
                    {"line_number": 3, "raw_description": "Free ORS", "quantity": "0",
                     "unit_price": "20", "line_total": "0"},
                    {"line_number": 9, "raw_description": "D" * 900, "quantity": "2",
                     "unit_price": "100", "line_total": "180.00"},  # post-discount total
                ],
            }
        )
        assert len(cleaned["vendor_name"]) == 200
        assert cleaned["invoice_number"] == "INV 42"
        assert cleaned["invoice_date"] is None
        assert cleaned["currency"] == "INR"
        assert cleaned["admission_days"] is None
        assert cleaned["stated_grand_total"] is None
        items = cleaned["items"]
        assert [i["line_number"] for i in items] == [1, 2]
        assert items[0]["raw_description"] == "Syrup 100ml"
        assert items[0]["quantity"] == D("0.500") and items[0]["bbox"] is None
        assert len(items[1]["raw_description"]) == 500
        assert items[1]["line_total"] < items[1]["quantity"] * items[1]["unit_price"]

    def test_sanitizer_rejects_a_bill_of_only_credits(self) -> None:
        with pytest.raises(ExtractionError, match="No billable line items"):
            sanitize_bill_payload(
                {"items": [{"raw_description": "Discount", "line_total": "(50.00)"}]}
            )

    async def test_claude_unknown_ids_are_dropped_and_failures_fall_back(self) -> None:
        blocks = gst_pharmacy_blocks()

        class Messages:
            def __init__(self, replies: list[Any]) -> None:
                self.replies = replies

            async def create(self, **_: Any) -> Any:
                return self.replies.pop(0)

        def tool(payload: dict[str, Any]) -> Any:
            use = SimpleNamespace(type="tool_use", name=TOOL_NAME, id="t1", input=payload)
            return SimpleNamespace(stop_reason="tool_use", content=[use])

        payload = {
            "vendor_name": "City Medicals", "invoice_number": None, "invoice_date": None,
            "currency": "INR", "admission_days": None, "stated_grand_total": "212.00",
            "items": [
                {"line_number": 1, "page_number": 1, "source_block_ids": [13, 999],
                 "raw_description": "DOLO 650 TAB 1x15", "quantity": "2", "unit_price": "33.60",
                 "tax_rate_applied": "5", "tax_amount": "3.20", "line_total": "67.20"},
                {"line_number": 2, "page_number": 1, "source_block_ids": [13],
                 "raw_description": "Coupon", "quantity": None, "unit_price": None,
                 "tax_rate_applied": None, "tax_amount": None, "line_total": "-20.00"},
            ],
        }
        client = SimpleNamespace(messages=Messages([tool(payload)]))
        bill = await extract_structured_bill(blocks, client=client, use_llm=True)
        assert len(bill.items) == 1 and bill.items[0].bbox is not None

        prose = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text")])
        failing = SimpleNamespace(messages=Messages([prose, prose, prose]))
        with pytest.raises(ExtractionError, match="after 3 attempts"):
            await extract_structured_bill(blocks, client=failing, use_llm=True)
        failing = SimpleNamespace(messages=Messages([prose, prose, prose]))
        fallback = await extract_structured_bill(
            blocks, client=failing, use_llm=True, fallback=True
        )
        assert len(fallback.items) == 2  # the deterministic parser read the bill instead

        truncated = SimpleNamespace(stop_reason="max_tokens", content=[])
        with pytest.raises(ExtractionError, match="max_tokens"):
            await extract_structured_bill(
                blocks, client=SimpleNamespace(messages=Messages([truncated])), use_llm=True
            )


# ======================================================================================
# 4. Normaliser and resolver
# ======================================================================================


class TestNormaliser:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Dolo 650", 1), ("Augmentin 625", 1), ("Pan 40", 1), ("Syrup 100ml", 1),
            ("Tab 500mg", 1), ("Povidone Iodine 10% w/v", 1), ("Engine Oil 5W30", 1),
            ("Sterile Gauze 10x10 cm", 1), ("Dressing 4 x 4 in", 1),
            ("1x10", 10), ("1*10", 10), ("strip of 15", 15), ("Lantus cartridge of 5", 5),
            ("10's", 10), ("(10 tabs)", 10), ("10x10", 100), ("50x50", 500),
        ],
    )
    def test_pack_multiplier_guards(self, raw: str, expected: int) -> None:
        assert extract_pack_multiplier(raw) == expected

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("Ceftriaxone 1g Injection", "Ceftriaxone 1000mg Injection"),
            ("Vitamin B12 0.5mg", "Vitamin B12 500mcg"),
            ("Normal Saline 1l", "Normal Saline 1000ml"),
            ("Augmentin 625 Tablet", "Amoxicillin 500mg + Clavulanic Acid 125mg Tablet"),
        ],
    )
    def test_equivalent_strengths_do_not_conflict(self, left: str, right: str) -> None:
        assert not dosages_conflict(extract_dosage_tokens(left), extract_dosage_tokens(right))

    def test_real_strength_difference_still_conflicts(self) -> None:
        one_mg, half_mg = extract_dosage_tokens("B12 1mg"), extract_dosage_tokens("B12 500mcg")
        assert dosages_conflict(one_mg, half_mg)

    @pytest.mark.parametrize("raw", ["", "   ", "!!!", "-- / --", "x" * 100_000, "(" * 5000])
    def test_hostile_queries_are_safe(self, raw: str) -> None:
        query = prepare_query(raw)
        assert len(query.raw) <= 500
        assert query.pack_multiplier >= 1

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, None), (D("NaN"), None), ("nan", None), (float("inf"), None), ("abc", None),
         (D("0.75"), D("0.75")), (1.5, D("1"))],
    )
    def test_similarity_values_are_finite(self, value: Any, expected: Decimal | None) -> None:
        assert _finite_similarity(value) == expected


# ======================================================================================
# 5. Rules: GST reform, invariants, duplicates, grand total
# ======================================================================================

AMOX_5 = ref(
    "PH-AMOXCLAV-625-TAB", "Amoxicillin 500mg + Clavulanic Acid 125mg Tablet",
    "PHARMACY", "TAB", "20.40", "5.00",
)
AUTO_PART = ref(
    "AP-OILFILTER", "Oil Filter Element", "AUTO_PART", "UNIT", "350.00", "18.00",
    source="OEM_STANDARD_RATE_2025",
)


class TestRules:
    def _taxed_amox(self) -> Any:
        # 10 x 20.40 = 204.00 + 12% GST 24.48 = 228.48, tax-exclusive.
        return line(1, "AUGMENTIN 625", "10", "20.40", "228.48", tax="24.48", rate="12",
                    reference=AMOX_5)

    def test_twelve_percent_is_lawful_before_the_reform(self) -> None:
        item = self._taxed_amox()
        assert statutory_tax_rate(item, date(2025, 9, 21)) == D("12.00")
        assert check_tax_slabs([item], "INR", date(2025, 9, 21)) == []
        result = ForensicsEngine().audit([item], invoice_date=date(2025, 9, 21))
        assert result.total_overcharge == D("0.00")
        assert_conserved(result)

    def test_twelve_percent_is_flagged_after_the_reform(self) -> None:
        item = self._taxed_amox()
        for invoice_date in (date(2025, 9, 22), None):
            findings = check_tax_slabs([item], "INR", invoice_date)
            assert [f.rule_code.value for f in findings] == ["TAX_SLAB_VIOLATION"]
            assert findings[0].fair_amount == D("10.20")  # 5% of 204.00
        result = ForensicsEngine().audit([item], invoice_date=date(2026, 1, 5))
        assert result.total_overcharge == D("14.28")  # 24.48 - 10.20
        assert_conserved(result)

    def test_reform_does_not_touch_other_slabs(self) -> None:
        part = line(1, "OIL FILTER", "1", "350.00", "413.00", tax="63.00", rate="18",
                    reference=AUTO_PART)
        assert statutory_tax_rate(part, date(2024, 1, 1)) == D("18.00")
        old_12 = line(1, "AUGMENTIN", "1", "20.40", "22.85", tax="2.45", rate="12",
                      reference=AMOXCLAV)  # catalogue still at 12%: nothing to allow
        assert statutory_tax_rate(old_12, date(2024, 1, 1)) == D("12.00")

    def test_mrp_inclusive_receipt_is_not_flagged(self) -> None:
        # MRP receipt: 2 x 20.40 = 40.80 with the 5% GST (1.94) already inside the price.
        item = line(1, "AUGMENTIN 625", "2", "20.40", "40.80", tax="1.94", rate="5",
                    reference=AMOX_5)
        result = ForensicsEngine().audit([item], invoice_date=date(2026, 2, 1))
        assert result.findings == [] and result.total_overcharge == D("0.00")

    def test_invariant_on_extreme_and_unmatched_bills(self) -> None:
        extreme = [
            line(1, "IMPLANT", "1", "99999999.99", "99999999.99", reference=AMOX_5),
            line(2, "UNKNOWN ITEM", "0.001", "0.01", "0.00"),
            line(3, "UNKNOWN ITEM 2", "999", "0.00", "0.00"),
            line(4, "OVERSTATED", "1", "10.00", "1000.00"),
        ]
        for invoice_date in (None, date(2020, 1, 1)):
            result = ForensicsEngine().audit(
                extreme, stated_grand_total=D("1.00"), admission_days=1, invoice_date=invoice_date
            )
            assert_conserved(result)
            assert result.total_overcharge >= 0
        unmatched = [line(i, f"MYSTERY {i}", "1", "50.00", "50.00") for i in range(1, 4)]
        result = ForensicsEngine().audit(unmatched)
        assert result.total_overcharge == D("0.00")
        assert {v.status for v in result.line_verdicts} == {"UNMATCHED"}
        assert_conserved(ForensicsEngine().audit([]))

    def test_line_discounted_below_the_ceiling_is_not_an_overcharge(self) -> None:
        insulin = ref("PH-INSGLAR-100-CART", "Insulin Glargine 100IU/ml Cartridge", "PHARMACY",
                      "UNIT", "590.00", "5.00")
        # 5 x 614.16 = 3070.80 listed, but the coupon brought the line to 2890.25 (< 2950.00).
        item = line(1, "LANTUS CARTRIDGE", "5", "614.16", "2890.25", rate="5", reference=insulin)
        result = ForensicsEngine().audit([item])
        assert result.findings == [] and result.total_overcharge == D("0.00")
        # Still above the ceiling value after the discount: flagged on what was charged.
        pricier = line(1, "LANTUS CARTRIDGE", "5", "700.00", "3200.00", rate="5",
                       reference=insulin)
        (finding,) = ForensicsEngine().audit([pricier]).findings
        assert finding.billed_amount == D("3200.00") and finding.overcharge_delta == D("250.00")
        assert "after the discount" in finding.explanation

    def test_discounted_grand_total_is_never_flagged(self) -> None:
        items = [line(1, "CONSULTATION", "1", "500.00", "500.00"),
                 line(2, "DRESSING", "1", "300.00", "300.00")]
        result = ForensicsEngine().audit(items, stated_grand_total=D("650.00"))
        assert result.findings == [] and result.total_billed == D("800.00")

    def test_duplicates_ignore_punctuation_only_descriptions(self) -> None:
        dashes = [line(1, "--", "1", "10.00", "10.00"), line(2, "--", "1", "10.00", "10.00")]
        assert check_duplicate_charges(dashes, "INR") != []  # "--" is still a description
        repeats = [line(1, "X-RAY", "1", "300.00", "300.00"),
                   line(2, "x-ray ", "1", "300.00", "300.00")]
        assert [f.line_number for f in check_duplicate_charges(repeats, "INR")] == [2]


# ======================================================================================
# 6. Dispute letter
# ======================================================================================


def _report(**overrides: Any) -> AuditReportResponse:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    base: dict[str, Any] = {
        "job_id": uuid.uuid4(), "status": "COMPLETED", "current_stage": "COMPLETED",
        "filename": "bill.pdf", "file_sha256": "0" * 64, "currency": "INR",
        "vendor_name": None, "invoice_number": None,
        "invoice_date": None, "admission_days": None, "stated_grand_total": None,
        "total_billed": "100.00", "total_verified_fair": "100.00", "total_overcharge": "0.00",
        "error_message": None, "created_at": now, "updated_at": now, "total_pages": 1,
        "line_items": [], "findings": [], "line_verdicts": [],
    }
    base.update(overrides)
    return AuditReportResponse.model_validate(base)


class TestDisputeLetter:
    def test_zero_finding_letter(self) -> None:
        letter = build_dispute_letter(_report())
        markdown = letter["letter_markdown"]
        assert markdown.startswith("# Billing Audit Confirmation — Verified, No Disputed")
        assert "No disputed overcharges." in markdown
        assert "(number not stated)" in markdown and "the billing provider" in markdown
        assert letter["total_disputed"] == D("0.00")

    def test_pipes_and_newlines_cannot_break_tables(self) -> None:
        letter = build_dispute_letter(
            _report(vendor_name="Evil | Vendor\nInjected", invoice_number="A|B\r\n7")
        )["letter_markdown"]
        facts = [row for row in letter.splitlines() if row.startswith("| To") or
                 row.startswith("| Invoice")]
        assert len(facts) == 2
        for row in facts:
            cells = re.split(r"(?<!\\)\|", row)[1:-1]
            assert len(cells) == 2
        assert "Evil \\| Vendor Injected" in letter
        assert "\nInjected" not in letter


# ======================================================================================
# 7. Reference CSV importer
# ======================================================================================


class TestDatasetIngestor:
    def test_bom_semicolons_and_currency(self) -> None:
        data = (
            "﻿SKU;Name;Category;Unit;Ceiling (Rs);GST %;Source;Aliases;Bundled\r\n"
            "PH-X-1;Paracetamol 500mg Tablet;pharmacy;tab;₹1,250.50;5;NPPA;Crocin 500|Calpol;no\r\n"
            ";;;;;;;;\r\n"
            "AL-Y;Labour Hour;labour;hr;$1,200;18%;OEM;;\r\n"
        ).encode()
        result = parse_reference_csv(data)
        assert result.delimiter == ";" and result.encoding == "utf-8"
        assert result.blank_rows == 1 and result.rejected_rows == []
        first, second = result.entries
        assert first.ceiling_price == D("1250.50") and first.expected_tax_rate == D("5.00")
        assert first.aliases == ("Crocin 500", "Calpol")
        assert second.category.value == "AUTO_LABOR" and second.unit_of_measure.value == "HOUR"

    def test_bad_rows_are_rejected_not_fatal(self) -> None:
        data = (
            b"sku,name,category,ceiling,tax\n"
            b"A1,Negative,diagnostic,-5,0\n"
            b"A2,Not a number,diagnostic,NaN,0\n"
            b"A3,Infinite rate,diagnostic,10,inf\n"
            b"A4,Rate too high,diagnostic,10,150\n"
            b"A5,Good,diagnostic,10,0\n"
            b"A5,Duplicate,diagnostic,10,0\n"
            b"garbage line\n"
        )
        result = parse_reference_csv(data)
        assert [e.sku_code for e in result.entries] == ["A5"]
        assert len(result.rejected_rows) == 6
        assert all(r.reason for r in result.rejected_rows)

    def test_latin1_fallback_and_limits(self) -> None:
        csv_text = "sku,name,category,ceiling,tax\nB1,Café visit,procedure,100,0\n"
        result = parse_reference_csv(csv_text.encode("latin-1"))
        assert result.encoding == "latin-1" and result.entries[0].canonical_name == "Café visit"
        with pytest.raises(IngestError, match="missing required"):
            parse_reference_csv(b"foo,bar\n1,2\n")
        with pytest.raises(IngestError, match="larger than"):
            parse_reference_csv(b"x" * (25 * 1024 * 1024 + 1))


# ======================================================================================
# 8. Worker error messages
# ======================================================================================


class TestWorkerMessages:
    def test_internal_errors_become_plain_sentences(self) -> None:
        try:
            BoundingBox(x1="a", y1=0, x2=1, y2=1)
        except ValidationError as exc:
            validation = exc
        cases: list[tuple[BaseException, str]] = [
            (validation, "could not be read reliably"),
            (OperationalError("SELECT 1", {}, Exception("connection refused")), "database error"),
            (RuntimeError("Traceback (most recent call last): boom"), "unexpected error"),
            (FileNotFoundError("/srv/uploads/x.pdf"), "no longer available"),
            (TimeoutError(), "took too long"),
        ]
        for exc, phrase in cases:
            message = user_error_message(exc)
            assert phrase in message
            assert "http" not in message and "Traceback" not in message and "/srv" not in message

    def test_user_facing_errors_pass_through_without_urls(self) -> None:
        exc = ExtractionError(
            "No billable line items found. For further information visit https://errors.pydantic.dev/x"
        )
        assert user_error_message(exc) == "No billable line items found."
        assert user_error_message(DocumentError(PASSWORD_PROTECTED_MESSAGE)) == (
            PASSWORD_PROTECTED_MESSAGE
        )


# ======================================================================================
# 9. Live API (PostgreSQL + Redis)
# ======================================================================================


@pytest.fixture
async def api(live_infra: None) -> AsyncIterator[tuple[AsyncClient, RecordingQueue]]:
    queue = RecordingQueue()
    app.state.arq_pool = queue
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        http.created_jobs = []  # type: ignore[attr-defined]
        yield http, queue
        for job_id in http.created_jobs:  # type: ignore[attr-defined]
            await http.delete(f"/api/v1/jobs/{job_id}")
    app.state.arq_pool = None


async def _set_job(job_id: str, **values: Any) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(update(AuditJob).where(AuditJob.id == uuid.UUID(job_id)).values(**values))
        await db.commit()


@pytest.mark.live_db
class TestLiveApiHardening:
    async def test_upload_validation(self, api: tuple[AsyncClient, RecordingQueue]) -> None:
        http, queue = api
        empty = await upload(http, b"", "bill.pdf")
        assert empty.status_code == 400 and "empty" in empty.json()["detail"]
        spoof = await upload(http, b"<svg></svg>", "bill.PDF")
        assert spoof.status_code == 400
        ok = await upload(http, make_bill_pdf(nonce=uuid.uuid4().hex), "SCAN 01 (copy).PDF")
        assert ok.status_code == 202
        assert ok.json()["filename"] == "SCAN 01 (copy).PDF"
        assert len(queue.jobs) == 1

    async def test_cache_is_isolated_by_stay_and_currency(
        self, api: tuple[AsyncClient, RecordingQueue]
    ) -> None:
        http, _ = api
        pdf = make_bill_pdf(nonce=uuid.uuid4().hex)
        first = await upload(http, pdf, admission_days=3, currency="INR")
        assert first.status_code == 202
        again = await upload(http, pdf, admission_days=3, currency="inr")
        assert again.status_code == 200 and again.json()["job_id"] == first.json()["job_id"]
        other_stay = await upload(http, pdf, admission_days=4, currency="INR")
        other_currency = await upload(http, pdf, admission_days=3, currency="USD")
        ids = {first.json()["job_id"], other_stay.json()["job_id"], other_currency.json()["job_id"]}
        assert len(ids) == 3

    async def test_malformed_ids_and_pages(self, api: tuple[AsyncClient, RecordingQueue]) -> None:
        http, _ = api
        assert (await http.get("/api/v1/jobs/not-a-uuid")).status_code == 422
        assert (await http.delete("/api/v1/jobs/../../etc")).status_code in (404, 422)
        assert (await http.delete(f"/api/v1/jobs/{uuid.uuid4()}")).status_code == 404
        response = await upload(http, make_bill_pdf(nonce=uuid.uuid4().hex))
        job_id = response.json()["job_id"]
        assert (await http.get(f"/api/v1/jobs/{job_id}/pages/0")).status_code == 422
        assert (await http.get(f"/api/v1/jobs/{job_id}/pages/99")).status_code == 404
        detail = (await http.get("/api/v1/jobs/not-a-uuid")).json()["detail"]
        assert all("url" not in issue and "input" not in issue for issue in detail)

    async def test_delete_never_leaves_the_upload_folder(
        self, api: tuple[AsyncClient, RecordingQueue], tmp_path: Path
    ) -> None:
        http, _ = api
        outside = tmp_path / "precious.txt"
        outside.write_text("keep me")
        response = await upload(http, make_bill_pdf(nonce=uuid.uuid4().hex))
        job_id = response.json()["job_id"]
        traversal = str(Path(settings.UPLOAD_DIR) / ".." / ".." / outside)
        await _set_job(job_id, file_path=traversal)
        assert (await http.delete(f"/api/v1/jobs/{job_id}")).status_code == 204
        assert outside.read_text() == "keep me"
        assert (await http.delete(f"/api/v1/jobs/{job_id}")).status_code == 404

    async def test_retry_endpoint(
        self, api: tuple[AsyncClient, RecordingQueue], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        http, queue = api
        response = await upload(http, make_bill_pdf(nonce=uuid.uuid4().hex))
        job_id = response.json()["job_id"]

        running = await http.post(f"/api/v1/jobs/{job_id}/retry")
        assert running.status_code == 409  # freshly queued: still running

        await _set_job(job_id, status=JobStatus.FAILED.value, current_stage="FAILED",
                       error_message="boom")
        retried = await http.post(f"/api/v1/jobs/{job_id}/retry")
        assert retried.status_code == 202 and retried.json()["status"] == "QUEUED"
        arq_ids = [kwargs["_job_id"] for _, _, kwargs in queue.jobs]
        assert arq_ids[0] == f"audit:{job_id}"
        assert arq_ids[1].startswith(f"audit:{job_id}:retry:")  # ARQ would drop a reused id
        report = (await http.get(f"/api/v1/jobs/{job_id}")).json()
        assert report["status"] == "QUEUED" and report["error_message"] is None

        # A job stuck PROCESSING past the stale threshold (a dead worker) can be retried.
        await _set_job(job_id, status=JobStatus.PROCESSING.value)
        assert (await http.post(f"/api/v1/jobs/{job_id}/retry")).status_code == 409
        monkeypatch.setattr(routes_jobs, "RETRY_STALE_AFTER", timedelta(0))
        assert (await http.post(f"/api/v1/jobs/{job_id}/retry")).status_code == 202

        await _set_job(job_id, status=JobStatus.COMPLETED.value)
        assert (await http.post(f"/api/v1/jobs/{job_id}/retry")).status_code == 409

        await _set_job(job_id, status=JobStatus.FAILED.value, file_path="/nonexistent/x.pdf")
        assert (await http.post(f"/api/v1/jobs/{job_id}/retry")).status_code == 410
        assert (await http.post(f"/api/v1/jobs/{uuid.uuid4()}/retry")).status_code == 404

    async def test_blank_match_query(self, api: tuple[AsyncClient, RecordingQueue]) -> None:
        http, _ = api
        for raw in ("   ", "!!!"):
            response = await http.post(
                "/api/v1/reference/test-match", json={"raw_description": raw}
            )
            assert response.status_code in (400, 422)
