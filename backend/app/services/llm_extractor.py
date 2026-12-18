"""Structured extraction: positioned OCR blocks -> `DocumentExtractionResult`.

Two interchangeable back ends, selected by `settings.ANTHROPIC_API_KEY`:

* **Claude** (key set): one forced tool call, `submit_extracted_bill`. The tool payload is
  validated with Pydantic; on failure the exact validation error goes back to Claude as an
  `is_error` tool result and it tries again, up to 3 attempts in total. If Claude cannot
  produce a valid bill (API error, rate limit, timeout, truncated reply, 3 invalid attempts),
  the live path falls back to the deterministic parser and logs a warning.
* **Deterministic parser** (no key): rows are rebuilt from block geometry, a header row
  ("Qty / Rate / Amount") fixes the numeric columns, and the numbers of each row are read
  into those columns, by x position when a row is missing cells and by order otherwise.
  Offline, free and reproducible: tests and local runs use it.

In both modes the model or parser only *transcribes*. Numbers are copied as printed and
cleaned by the contract validators. Nothing here corrects a total or decides what is fair.
Bounding boxes are never taken from the model: each line's box is the deterministic union
of the OCR blocks it cites in `source_block_ids`.

Both paths run one shared sanitizer (`sanitize_bill_payload`) before contract validation:
credit/discount rows (negative amounts) and free zero-quantity lines are dropped, control
characters stripped, strings clamped to their column sizes, line numbers made sequential and
amounts checked against `Numeric(12, 2)`.
"""

from __future__ import annotations

import itertools
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.schemas.contracts import (
    MONEY_MAX_ABS,
    BoundingBox,
    DocumentExtractionResult,
    clean_percent,
    clean_quantity,
    parse_invoice_date,
    parse_money,
    sanitize_text,
)
from app.services.ocr_pipeline import OcrTextBlock

logger = logging.getLogger("veritas.extractor")

TOOL_NAME: Final = "submit_extracted_bill"
MAX_ATTEMPTS: Final = 3
MAX_OUTPUT_TOKENS: Final = 16000
REQUEST_TIMEOUT_S: Final = 120.0
_MONEY_QUANTUM: Final = Decimal("0.01")
_ZERO: Final = Decimal("0")

VENDOR_NAME_MAX: Final = 200
INVOICE_NUMBER_MAX: Final = 100
DESCRIPTION_MAX: Final = 500
ADMISSION_DAYS_MAX: Final = 365

NO_ITEMS_MESSAGE: Final = (
    "No billable line items found. Ensure the image is a clear itemized invoice with prices "
    "and quantities (not a handwritten prescription or summary receipt)."
)
AMOUNTS_TOO_LARGE_MESSAGE: Final = (
    "The amounts on this bill are too large to audit. Please check that the document is a "
    "real itemized bill."
)


class ExtractionError(RuntimeError):
    """No valid structured bill could be produced. The message is user-facing."""


# --------------------------------------------------------------------------------------
# Prompt formatting and deterministic geometry
# --------------------------------------------------------------------------------------


def format_block(block: OcrTextBlock) -> str:
    b = block.bbox
    return (
        f"[B{block.block_id} | P{block.page_number} | "
        f"({b.x1:.3f},{b.y1:.3f},{b.x2:.3f},{b.y2:.3f})] {block.text}"
    )


def format_blocks_for_prompt(blocks: Sequence[OcrTextBlock]) -> str:
    lines: list[str] = []
    current_page: int | None = None
    for block in sorted(blocks, key=lambda b: (b.page_number, b.block_id)):
        if block.page_number != current_page:
            current_page = block.page_number
            lines.append(f"=== Page {current_page} ===")
        lines.append(format_block(block))
    return "\n".join(lines)


def union_bbox(
    blocks_by_id: dict[int, OcrTextBlock], block_ids: Iterable[int], page_number: int
) -> BoundingBox | None:
    """Union of the cited blocks on `page_number`. Unknown or off-page ids are ignored."""
    boxes = [
        blocks_by_id[i].bbox
        for i in block_ids
        if i in blocks_by_id and blocks_by_id[i].page_number == page_number
    ]
    if not boxes:
        return None
    return BoundingBox(
        x1=min(b.x1 for b in boxes),
        y1=min(b.y1 for b in boxes),
        x2=max(b.x2 for b in boxes),
        y2=max(b.y2 for b in boxes),
    )


# --------------------------------------------------------------------------------------
# Shared post-extraction sanitizer (Claude and offline paths)
# --------------------------------------------------------------------------------------

_ALNUM_RE: Final = re.compile(r"[A-Za-z0-9]")
_LEADING_INT_RE: Final = re.compile(r"^\s*(\d{1,4})")
_CURRENCY_ALIASES: Final = {
    "₹": "INR", "RS": "INR", "RS.": "INR", "RUPEES": "INR", "RUPEE": "INR", "INR": "INR",
    "$": "USD", "USD": "USD", "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP",
}


def _as_positive_int(value: Any, default: int | None) -> int | None:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 1 else default
    if isinstance(value, str):
        match = _LEADING_INT_RE.match(value)
        if match:
            number = int(match.group(1))
            return number if number >= 1 else default
    return default


def _currency_code(value: Any) -> str:
    if isinstance(value, str):
        token = value.strip().upper()
        token = _CURRENCY_ALIASES.get(token, _CURRENCY_ALIASES.get(token.rstrip("."), token))
        if re.fullmatch(r"[A-Z]{3}", token):
            return token
    return settings.DEFAULT_CURRENCY


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _sanitize_item(
    raw: dict[str, Any], index: int, problems: list[str]
) -> dict[str, Any] | None:
    """One cleaned line, or None. Unreadable values are recorded in `problems`; credit rows
    (negative amounts) and free zero-quantity lines are dropped without a problem."""
    where = f"items.{index}"
    description = sanitize_text(raw.get("raw_description"), DESCRIPTION_MAX)
    if description is None or not _ALNUM_RE.search(description):
        problems.append(f"{where}.raw_description: missing or unreadable")
        return None

    total = parse_money(raw.get("line_total"))
    if total is None:
        problems.append(f"{where}.line_total: missing or unreadable ({raw.get('line_total')!r})")
        return None
    if total < 0:
        return None  # coupon, discount, refund or other credit row

    raw_qty = raw.get("quantity")
    if _blank(raw_qty):
        quantity = Decimal("1.000")
    else:
        try:
            quantity = clean_quantity(raw_qty)
        except ValueError:
            numeric = parse_money(raw_qty) if not isinstance(raw_qty, Decimal) else raw_qty
            if numeric is not None and numeric <= 0:
                return None  # free scheme / bonus line, or a credit row
            problems.append(f"{where}.quantity: cannot read {raw_qty!r} as a quantity")
            return None

    raw_price = raw.get("unit_price")
    if _blank(raw_price):
        unit_price = (total / quantity).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    else:
        parsed_price = parse_money(raw_price)
        if parsed_price is None:
            problems.append(f"{where}.unit_price: cannot read {raw_price!r} as an amount")
            return None
        if parsed_price < 0:
            return None
        unit_price = parsed_price

    raw_tax = raw.get("tax_amount")
    tax_amount = parse_money(raw_tax) if not _blank(raw_tax) else Decimal("0.00")
    if tax_amount is None:
        problems.append(f"{where}.tax_amount: cannot read {raw_tax!r} as an amount")
        tax_amount = Decimal("0.00")
    if tax_amount < 0:
        return None

    raw_rate = raw.get("tax_rate_applied")
    tax_rate: Decimal | None = None
    if not _blank(raw_rate):
        try:
            tax_rate = clean_percent(raw_rate)
        except ValueError:
            problems.append(f"{where}.tax_rate_applied: cannot read {raw_rate!r} as a rate")
        if tax_rate is not None and not _ZERO <= tax_rate <= Decimal("100"):
            problems.append(f"{where}.tax_rate_applied: {tax_rate} is outside 0-100")
            tax_rate = None

    if quantity * unit_price > MONEY_MAX_ABS:
        problems.append(f"{where}: quantity x unit price is implausibly large")
        return None

    bbox: BoundingBox | None = None
    raw_bbox = raw.get("bbox")
    if raw_bbox is not None:
        try:
            bbox = BoundingBox.model_validate(raw_bbox)
        except (ValidationError, ValueError, TypeError):
            bbox = None

    return {
        "line_number": _as_positive_int(raw.get("line_number"), index + 1),
        "page_number": _as_positive_int(raw.get("page_number"), 1),
        "raw_description": description,
        "quantity": quantity,
        "unit_price": unit_price,
        "tax_rate_applied": tax_rate,
        "tax_amount": tax_amount,
        "line_total": total,
        "bbox": bbox,
    }


def sanitize_bill_payload(data: dict[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Clean an extracted bill before `DocumentExtractionResult` validation.

    * drops credit rows (any negative amount) and free zero-quantity lines;
    * strips control characters and clamps strings (vendor 200, invoice 100, line 500);
    * renumbers lines 1..n in (page, printed line) order;
    * keeps bounding boxes only when valid (`0 <= x1 < x2 <= 1`, same for y);
    * a bad date, currency, stay or grand total becomes None / the default, never an error.

    `strict=True` (Claude path) raises `ValueError` listing unreadable values, so the model
    can correct them; otherwise such rows are skipped. Raises `ExtractionError` when no
    billable line is left or the amounts exceed what the database can store.
    """
    raw_items = data.get("items")
    raw_items = raw_items if isinstance(raw_items, list) else []
    problems: list[str] = []
    indexed: list[tuple[int, int, int, dict[str, Any]]] = []
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            problems.append(f"items.{index}: not an object")
            continue
        item = _sanitize_item(raw, index, problems)
        if item is not None:
            indexed.append((item["page_number"], item["line_number"], index, item))
    if strict and problems:
        raise ValueError("; ".join(problems[:25]))
    if problems:
        logger.info("skipped %d unreadable line(s): %s", len(problems), "; ".join(problems[:5]))

    items = [item for _, _, _, item in sorted(indexed, key=lambda t: t[:3])]
    for number, item in enumerate(items, start=1):
        item["line_number"] = number
    if not items:
        raise ExtractionError(NO_ITEMS_MESSAGE)
    if sum((item["line_total"] for item in items), Decimal("0")) > MONEY_MAX_ABS:
        raise ExtractionError(AMOUNTS_TOO_LARGE_MESSAGE)

    stated = parse_money(data.get("stated_grand_total"))
    days = _as_positive_int(data.get("admission_days"), None)
    raw_date = data.get("invoice_date")
    invoice_date = raw_date if isinstance(raw_date, date) else parse_invoice_date(raw_date)
    return {
        "vendor_name": sanitize_text(data.get("vendor_name"), VENDOR_NAME_MAX),
        "invoice_number": sanitize_text(data.get("invoice_number"), INVOICE_NUMBER_MAX),
        "invoice_date": invoice_date,
        "currency": _currency_code(data.get("currency")),
        "admission_days": days if days is not None and days <= ADMISSION_DAYS_MAX else None,
        "stated_grand_total": stated if stated is not None and stated >= 0 else None,
        "items": items,
    }


def build_extraction(data: dict[str, Any], *, strict: bool = False) -> DocumentExtractionResult:
    """Sanitize, then validate. Raises `ExtractionError` with a user-facing message."""
    cleaned = sanitize_bill_payload(data, strict=strict)
    try:
        return DocumentExtractionResult.model_validate(cleaned)
    except ValidationError as exc:
        if strict:
            raise
        logger.warning("sanitized bill failed validation: %s", _validation_feedback(exc))
        raise ExtractionError(
            "The line items on this bill could not be read reliably. Please upload a clearer "
            "copy of the itemized bill."
        ) from exc


# --------------------------------------------------------------------------------------
# LLM payload schema
# --------------------------------------------------------------------------------------


class LlmLineCandidate(BaseModel):
    """One billed line as transcribed by Claude. Numbers stay strings until validated."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    line_number: int = Field(ge=1)
    page_number: int = Field(ge=1)
    source_block_ids: list[int] = Field(min_length=1)
    raw_description: str = Field(min_length=1)
    quantity: str | None = None
    unit_price: str | None = None
    tax_rate_applied: str | None = None
    tax_amount: str | None = None
    line_total: str = Field(min_length=1)


class LlmBillPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    currency: str | None = None
    admission_days: int | None = None
    stated_grand_total: str | None = None
    items: list[LlmLineCandidate] = Field(min_length=1)


_NUMERIC_ITEM_FIELDS: Final = frozenset(
    {"quantity", "unit_price", "tax_rate_applied", "tax_amount", "line_total"}
)


def _as_text(value: Any) -> Any:
    # JSON numbers arrive as Python int/float; keep their printed form, never float maths.
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


def _stringify_numbers(payload: dict[str, Any]) -> dict[str, Any]:
    data = dict(payload)
    if "stated_grand_total" in data:
        data["stated_grand_total"] = _as_text(data["stated_grand_total"])
    items = data.get("items")
    if isinstance(items, list):
        data["items"] = [
            {k: (_as_text(v) if k in _NUMERIC_ITEM_FIELDS else v) for k, v in item.items()}
            if isinstance(item, dict)
            else item
            for item in items
        ]
    return data


def payload_to_extraction(
    payload: dict[str, Any], blocks: Sequence[OcrTextBlock]
) -> DocumentExtractionResult:
    """Validate a tool payload and attach deterministic bounding boxes.

    Raises `pydantic.ValidationError` (or `ValueError`) with a message fit to send back to
    the model. Ids outside the extracted blocks are dropped; a line citing only unknown
    ids is an error (its position on the page would be lost).
    """
    parsed = LlmBillPayload.model_validate(_stringify_numbers(payload))
    blocks_by_id = {b.block_id: b for b in blocks}
    unknown = sorted(
        {
            i
            for item in parsed.items
            if not any(j in blocks_by_id for j in item.source_block_ids)
            for i in item.source_block_ids
        }
    )
    if unknown:
        raise ValueError(f"source_block_ids reference blocks that do not exist: {unknown}")

    items: list[dict[str, Any]] = []
    for item in parsed.items:
        known = [i for i in item.source_block_ids if i in blocks_by_id]
        items.append(
            {
                "line_number": item.line_number,
                "page_number": item.page_number,
                "raw_description": item.raw_description,
                "quantity": item.quantity,
                "unit_price": item.unit_price,
                "tax_rate_applied": item.tax_rate_applied,
                "tax_amount": item.tax_amount,
                "line_total": item.line_total,
                "bbox": union_bbox(blocks_by_id, known, item.page_number),
            }
        )
    return build_extraction(
        {
            "vendor_name": parsed.vendor_name,
            "invoice_number": parsed.invoice_number,
            "invoice_date": parsed.invoice_date,
            "currency": parsed.currency,
            "admission_days": parsed.admission_days,
            "stated_grand_total": parsed.stated_grand_total,
            "items": items,
        },
        strict=True,
    )


_NULLABLE_STRING: Final = {"type": ["string", "null"]}

EXTRACTION_TOOL: Final[dict[str, Any]] = {
    "name": TOOL_NAME,
    "description": (
        "Submit every billed line item of the document, transcribed exactly as printed, "
        "with the ids of the text blocks each line was read from."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "vendor_name": {**_NULLABLE_STRING, "description": "Hospital, pharmacy or garage."},
            "invoice_number": {**_NULLABLE_STRING, "description": "Bill/invoice number."},
            "invoice_date": {**_NULLABLE_STRING, "description": "Invoice date as printed."},
            "currency": {**_NULLABLE_STRING, "description": "ISO 4217 code, e.g. INR."},
            "admission_days": {
                "type": ["integer", "null"],
                "description": "Length of hospital stay in days, only if printed.",
            },
            "stated_grand_total": {
                **_NULLABLE_STRING,
                "description": (
                    "The bill's final payable total exactly as printed (Grand Total, Net "
                    "Payable, Total Invoice Amount), or null. Never MRP Total or Subtotal."
                ),
            },
            "items": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "line_number": {
                            "type": "integer",
                            "description": "1, 2, 3 ... in document order, across pages.",
                        },
                        "page_number": {"type": "integer"},
                        "source_block_ids": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "integer"},
                            "description": "Ids N of the [BN ...] blocks this line came from.",
                        },
                        "raw_description": {"type": "string"},
                        "quantity": {**_NULLABLE_STRING, "description": "As printed, or null."},
                        "unit_price": {**_NULLABLE_STRING, "description": "As printed, or null."},
                        "tax_rate_applied": {
                            **_NULLABLE_STRING,
                            "description": (
                                "Total GST/tax percentage for this line, or null. With CGST "
                                "and SGST columns, give their combined rate (2.5% + 2.5% = 5)."
                            ),
                        },
                        "tax_amount": {**_NULLABLE_STRING, "description": "As printed, or null."},
                        "line_total": {"type": "string", "description": "Line amount as printed."},
                    },
                    "required": [
                        "line_number", "page_number", "source_block_ids", "raw_description",
                        "quantity", "unit_price", "tax_rate_applied", "tax_amount", "line_total",
                    ],
                },
            },
        },
        "required": [
            "vendor_name", "invoice_number", "invoice_date", "currency", "admission_days",
            "stated_grand_total", "items",
        ],
    },
}

SYSTEM_PROMPT: Final = """\
You transcribe itemized bills (hospital, pharmacy, auto repair) into structured line items \
for an audit system. The audit itself is done later by deterministic code, so your only job \
is faithful transcription.

The document arrives as text blocks, one per line: [B<id> | P<page> | (x1,y1,x2,y2)] <text>. \
Coordinates are normalised page positions; blocks on the same row share similar y values.

Rules:
- Return one item per billed line (medicine, test, procedure, room-day, part, labour). An item \
name that wraps onto the next row is one item: join the text and cite both blocks.
- Copy every number exactly as printed, as a string. Never calculate, correct, round, \
convert or fill in numbers. If a column is not printed for a line, use null.
- Never emit these as items: subtotal, MRP total, savings, coupons, discounts, cashback, \
round-off, advance or deposit, insurance/TPA or co-pay adjustments, returns, credit notes, \
amount in words, tax-summary or HSN/GST breakup tables (taxable value, CGST, SGST, IGST rows), \
grand-total rows, and any browser or app chrome around a screenshot (URLs, tabs, buttons).
- stated_grand_total is the final payable amount (Grand Total, Net Payable, Total Invoice \
Amount), not the MRP total or subtotal. Use null if none is printed.
- invoice_date is the date printed as the invoice or bill date, copied as printed.
- tax_rate_applied is the line's total GST rate: with separate CGST and SGST columns, give \
their sum (2.5% + 2.5% -> "5").
- source_block_ids must list the ids of every block containing that line's text, from the \
same page as page_number. Only use ids that appear in the document. Never invent coordinates.
- Number line_number 1, 2, 3 ... in document order across all pages.
- Call the submit_extracted_bill tool exactly once with the result."""


# --------------------------------------------------------------------------------------
# Claude back end
# --------------------------------------------------------------------------------------


class MessagesClient(Protocol):
    """The slice of `anthropic.AsyncAnthropic` used here (lets tests inject a fake)."""

    @property
    def messages(self) -> Any: ...


def _validation_feedback(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        problems = [
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors(include_url=False)
        ]
        return "; ".join(problems[:25])
    return str(exc)


async def _extract_with_claude(
    blocks: Sequence[OcrTextBlock], client: MessagesClient
) -> DocumentExtractionResult:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "Extract the bill below. Call submit_extracted_bill with the result.\n\n"
                + format_blocks_for_prompt(blocks)
            ),
        }
    ]
    last_error = "no attempt made"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = await client.messages.create(
            model=settings.CLAUDE_MODEL,
            max_tokens=MAX_OUTPUT_TOKENS,
            system=SYSTEM_PROMPT,
            tools=[EXTRACTION_TOOL],
            tool_choice={"type": "tool", "name": TOOL_NAME},
            messages=messages,
        )
        if getattr(response, "stop_reason", None) == "max_tokens":
            raise ExtractionError(
                "Claude's extraction was cut off at max_tokens; the bill is too long to "
                "transcribe in one call"
            )
        content = list(getattr(response, "content", None) or [])
        tool_use = next(
            (
                b for b in content
                if getattr(b, "type", None) == "tool_use" and getattr(b, "name", None) == TOOL_NAME
            ),
            None,
        )
        messages.append({"role": "assistant", "content": content})
        if tool_use is None:
            last_error = "the response did not call submit_extracted_bill"
            messages.append(
                {"role": "user", "content": "Call the submit_extracted_bill tool with the result."}
            )
            continue
        try:
            payload = tool_use.input if isinstance(tool_use.input, dict) else {}
            result = payload_to_extraction(payload, blocks)
        except (ValidationError, ValueError) as exc:
            last_error = _validation_feedback(exc)
            logger.info("extraction attempt %d/%d invalid: %s", attempt, MAX_ATTEMPTS, last_error)
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use.id,
                            "is_error": True,
                            "content": (
                                f"Validation failed: {last_error}. Fix these problems and "
                                "call submit_extracted_bill again with the complete bill."
                            ),
                        }
                    ],
                }
            )
            continue
        return result
    raise ExtractionError(
        f"Claude extraction failed validation after {MAX_ATTEMPTS} attempts: {last_error}"
    )


async def _call_claude(blocks: Sequence[OcrTextBlock]) -> DocumentExtractionResult:
    import anthropic

    async with anthropic.AsyncAnthropic(
        api_key=settings.ANTHROPIC_API_KEY, timeout=REQUEST_TIMEOUT_S, max_retries=2
    ) as client:
        try:
            return await _extract_with_claude(blocks, client)
        except anthropic.AuthenticationError as exc:
            raise ExtractionError("Anthropic API rejected ANTHROPIC_API_KEY") from exc
        except anthropic.RateLimitError as exc:
            raise ExtractionError("Anthropic API rate limit reached") from exc
        except anthropic.APITimeoutError as exc:  # before APIConnectionError: a subclass
            raise ExtractionError("the Anthropic API timed out") from exc
        except anthropic.APIConnectionError as exc:
            raise ExtractionError("cannot reach the Anthropic API") from exc
        except anthropic.APIStatusError as exc:  # 5xx, 529 overloaded, 4xx
            raise ExtractionError(f"Anthropic API error {exc.status_code}") from exc


# --------------------------------------------------------------------------------------
# Deterministic offline parser
# --------------------------------------------------------------------------------------

Role = Literal[
    "serial", "hsn", "mrp", "discount", "taxable", "price", "qty", "tax_rate", "tax_amount",
    "total",
]
_IGNORED_ROLES: Final[frozenset[str]] = frozenset({"serial", "hsn", "discount", "taxable"})
_SUMMED_ROLES: Final[frozenset[str]] = frozenset({"tax_rate", "tax_amount"})

# Matched in this priority order; a later pattern cannot reuse an earlier match's span.
_HEADER_PATTERNS: Final[tuple[tuple[Role, re.Pattern[str]], ...]] = (
    ("tax_rate", re.compile(r"\b(?:[CSI]GST|UTGST|GST|TAX|VAT)\s*(?:%|\(\s*%\s*\)|RATE\b)")),
    ("taxable", re.compile(r"\bTAXABLE(?:\s*(?:VALUE|VAL|AMT|AMOUNT))?\b")),
    ("tax_amount", re.compile(r"\b(?:[CSI]GST|UTGST|GST|TAX|VAT)(?:\s*(?:AMT|AMOUNT))?\b")),
    ("discount", re.compile(r"\b(?:DISCOUNT|DISC|DIS)\b(?:\s*(?:%|\(\s*%\s*\)|AMT\b|AMOUNT\b))?")),
    ("hsn", re.compile(r"\b(?:HSN|SAC)(?:\s*/\s*SAC)?(?:\s*CODE)?\b")),
    ("mrp", re.compile(r"\bM\.?R\.?P\b\.?")),
    (
        "price",
        re.compile(
            r"\b(?:UNIT\s*PRICE|UNIT\s*RATE|(?:PRICE|RATE)\s*(?:/|PER)?\s*UNIT|RATE|PRICE)\b"
        ),
    ),
    ("qty", re.compile(r"\b(?:QTY|QUANTITY|NOS|UNITS)\b")),
    ("total", re.compile(r"\b(?:AMOUNT|AMT|TOTAL|VALUE|NET)\b")),
    ("serial", re.compile(r"(?:\bS\.?\s?NO\b|\bSR\.?\s?NO\b|\bSL\.?\s?NO\b|#)")),
)

_NUMBER_TOKEN_RE: Final = re.compile(
    r"^\(?[+-]?(?:₹|RS\.?|INR)?\d[\d,]*(?:\.\d+)?(?:/-)?%?\)?-?$", re.IGNORECASE
)
_CURRENCY_TOKEN_RE: Final = re.compile(r"^(?:₹|RS\.?|INR|RUPEES)$", re.IGNORECASE)
_LETTER_RE: Final = re.compile(r"[A-Za-z]")
_SERIAL_PREFIX_RE: Final = re.compile(r"^\d{1,3}[.)]$")

# Lab tests and procedures whose names begin with "Total": real line items, not totals.
_TOTAL_ITEM_WORDS: Final = (
    r"PROTEINS?|BILIRUBIN|CHOLESTEROL|IRON|IGE|T3|T4|PSA|KNEE|HIP|ABDOMINAL|LEUCOCYTE|LEUKOCYTE"
    r"|WBC|RBC|COUNT|CALCIUM|THYROIDECTOMY|HYSTERECTOMY|PARENTERAL|LIPIDS?|ACID|IRON|HCG"
)
_NON_ITEM_RE: Final = re.compile(
    r"\b(?:SUB\s*-?\s*TOTAL|SUBTOTAL|TOTAL(?!\s+(?:" + _TOTAL_ITEM_WORDS + r")\b)|GRAND"
    r"|NET\s+(?:AMOUNT|AMT|PAYABLE|VALUE)|AMOUNT\s+(?:PAYABLE|DUE|PAID|IN\s+WORDS|RECEIVED|CHARGEABLE)"
    r"|BALANCE|PAID|ADVANCE|DEPOSIT|DISCOUNT|DISC\s+AMT|ROUND(?:ING)?\s*-?\s*OFF|ROUNDING"
    r"|ROUNDED\s+OFF|CGST|SGST|IGST|UTGST|GSTIN|INVOICE|BILL\s*NO|RECEIPT\s*NO|DATE|PATIENT"
    r"|UHID|DOCTOR|PHONE|MOBILE|EMAIL|ADDRESS|PAGE\s+\d|ADMITTED|LENGTH\s+OF\s+STAY|THANK"
    r"|SAVINGS?|YOU\s+SAVED|SAVED|COUPON|PROMO(?:\s*CODE)?|CASH\s*BACK|LOYALTY|REDEEM(?:ED)?"
    r"|REWARD\s+POINTS|TAXABLE|TAX\s+SUMMARY|GST\s+SUMMARY|HSN\s+SUMMARY|TAX\s+BREAK\s*-?\s*UP"
    r"|TPA|CO\s*-?\s*PAY(?:MENT)?|INSURANCE\s+(?:CLAIM|ADJUSTMENT|SETTLEMENT|DEDUCTION)"
    r"|CLAIM\s+(?:ADJUSTMENT|SETTLED|AMOUNT)|REFUND(?:ED)?|RETURNED|CREDIT\s+NOTE|DEBIT\s+NOTE"
    r"|D\.?\s?L\.?\s*NO|DRUG\s+LIC(?:ENSE|ENCE)?|FSSAI|ORDER\s*(?:ID|NO)|ORIGINAL\s+FOR\s+RECIPIENT"
    r"|DUPLICATE\s+FOR\s+TRANSPORTER|TRIPLICATE\s+FOR\s+SUPPLIER|PAN\s*(?:NO|NUMBER)\b|PIN\s*CODE"
    r"|E\s*&\s*O\.?\s*E)\b"
    r"|https?://|\bwww\.|\b[A-Za-z0-9-]{3,}\.(?:com|in|net|org)\b",
    re.IGNORECASE,
)
_GRAND_TOTAL_RE: Final = re.compile(
    r"\b(?:GRAND\s+TOTAL|NETT?\s+(?:AMOUNT|PAYABLE|TOTAL|AMT)|AMOUNT\s+PAYABLE"
    r"|TOTAL\s+(?:AMOUNT|PAYABLE|DUE|BILL(?:\s+AMOUNT)?|INVOICE\s+(?:AMOUNT|VALUE))"
    r"|INVOICE\s+(?:TOTAL|AMOUNT|VALUE)|BILL\s+AMOUNT)\b",
    re.IGNORECASE,
)
# Totals that are never the payable bottom line.
_NOT_PAYABLE_TOTAL_RE: Final = re.compile(
    r"\b(?:M\.?R\.?P|SUB\s*-?\s*TOTAL|SUBTOTAL|SAVINGS?|SAVED|TAXABLE|DISCOUNTS?|COUPON"
    r"|TOTAL\s+(?:TAX|GST|CGST|SGST|IGST|QTY|QUANTITY|ITEMS?))\b",
    re.IGNORECASE,
)
_PLAIN_TOTAL_RE: Final = re.compile(r"\bTOTAL\b", re.IGNORECASE)
_SUBTOTAL_RE: Final = re.compile(r"\bSUB\s*-?\s*TOTAL\b|\bSUBTOTAL\b", re.IGNORECASE)
_TOTAL_VOCABULARY: Final = frozenset(
    {
        "TOTAL", "GRAND", "NET", "NETT", "AMOUNT", "AMT", "PAYABLE", "DUE", "BILL", "INVOICE",
        "VALUE", "FINAL", "RS", "INR", "USD", "EUR", "GBP", "RUPEES", "MRP", "M", "R", "P", "OF",
        "THE", "IN", "BE", "TO", "PAID", "ROUNDED", "INCL", "INCLUDING", "INCLUSIVE", "ALL",
        "TAXES", "TAX", "GST", "ONLY", "CHARGES", "AFTER", "BEFORE",
    }
)
_TAX_TABLE_RE: Final = re.compile(
    r"\b(?:TAXABLE\s*(?:AMT|AMOUNT|VALUE|VAL)|HSN\s*(?:/\s*SAC\s*)?SUMMARY|TAX\s+SUMMARY"
    r"|GST\s+SUMMARY|TAX\s+BREAK\s*-?\s*UP)\b",
    re.IGNORECASE,
)
_INVOICE_RE: Final = re.compile(
    r"\b(?:INVOICE|BILL|RECEIPT)\s*(?:NO|NUMBER|#)\.?\s*[:#-]?\s*([A-Z0-9][A-Z0-9/_-]*)",
    re.IGNORECASE,
)
_DATE_RE: Final = re.compile(
    r"\b(?:INVOICE\s+|BILL\s+|ORDER\s+)?DATE[D]?\s*[:-]?\s*(\d{1,4}[./-]\d{1,2}[./-]\d{1,4}"
    r"|\d{1,2}[\s-][A-Za-z]{3,9}[\s,-]+\d{2,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)
_ADMISSION_DAYS_RE: Final = re.compile(
    r"\b(?:ADMISSION|STAY|LENGTH\s+OF\s+STAY|LOS|DAYS\s+ADMITTED|NO\.?\s+OF\s+DAYS)\b\D{0,20}?"
    r"(\d{1,3})\s*(?:DAYS?)?\b",
    re.IGNORECASE,
)
_CURRENCY_HINT_RE: Final = re.compile(r"(₹|\bRS\.?|\bINR\b|\bUSD\b|\$|\bEUR\b|€|\bGBP\b|£)",
                                      re.IGNORECASE)
_CURRENCY_CODES: Final = {
    "₹": "INR", "RS": "INR", "RS.": "INR", "INR": "INR", "USD": "USD", "$": "USD",
    "EUR": "EUR", "€": "EUR", "GBP": "GBP", "£": "GBP",
}
_BUSINESS_NAME_RE: Final = re.compile(
    r"\b(?:HOSPITALS?|CLINICS?|PHARMACY|PHARMA|CHEMISTS?|DRUGS?|MEDICALS?|MEDICOS|HEALTH(?:CARE)?"
    r"|DIAGNOSTICS?|LABS?|LABORATORY|MOTORS|AUTOMOBILES?|GARAGE|SERVICE\s+CENT(?:RE|ER)|PVT|LTD"
    r"|LIMITED|LLP|STORES?|ENTERPRISES?)\b",
    re.IGNORECASE,
)
# A continuation row of a wrapped item name: pack/strength fragments or a bracketed note.
_CONTINUATION_HINT_RE: Final = re.compile(
    r"^\(|\b\d+(?:\.\d+)?\s*(?:ML|MG|MCG|G|GM|IU|L|TABS?|CAPS?|S|'S)\b|\b\d+\s*[X*]\s*\d+\b",
    re.IGNORECASE,
)
_CONNECTOR_END_RE: Final = re.compile(r"(?:\b(?:OF|AND|WITH|FOR|IN|&)|[+\-/,(&])$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Token:
    text: str
    x1: float  # reading-frame x, normalised
    x2: float

    @property
    def x(self) -> float:
        return (self.x1 + self.x2) / 2


# Words OCR often splits inside ("AMOUN T", "S ubtotal", "I T EM"). Rejoined only when the
# pieces spell one of these exactly, so ordinary text is never merged.
_HEAL_VOCABULARY: Final = frozenset(
    {
        "ITEM", "ITEMS", "NAME", "AMOUNT", "UNIT", "UNITS", "BATCH", "PRICE", "TOTAL", "SUBTOTAL",
        "QTY", "QUANTITY", "RATE", "DISC", "DISCOUNT", "NET", "NETT", "PAYABLE", "TAXABLE",
        "EXPIRY", "GST", "CGST", "SGST", "IGST", "UTGST", "INVOICE", "GRAND", "SAVINGS",
        "COUPON", "PRODUCT", "DESCRIPTION", "PARTICULARS", "PACKING", "PACK", "MRP", "HSN",
        "BALANCE", "ADVANCE", "DEPOSIT", "ROUND", "AMT", "VALUE", "CHARGES", "SERVICE",
    }
)
_WORDISH_RE: Final = re.compile(r"^[A-Za-z]+[%.:]?$")


def _heal_tokens(tokens: list[_Token]) -> list[_Token]:
    """Rejoin words that OCR split into pieces: a vocabulary word ("AMOUN T" -> "AMOUNT"), or
    a run of 3+ letter fragments of at most two letters ("L AN T US" -> "LANTUS")."""
    healed: list[_Token] = []
    i = 0
    while i < len(tokens):
        merged = 0
        for span in (4, 3, 2):
            group = tokens[i : i + span]
            if len(group) < span or not all(_WORDISH_RE.match(t.text) for t in group[:-1]):
                continue
            if not _WORDISH_RE.match(group[-1].text) or not any(len(t.text) == 1 for t in group):
                continue
            joined = "".join(t.text for t in group)
            if joined.rstrip("%.:").upper() in _HEAL_VOCABULARY:
                merged = span
                break
        if not merged:
            run = 0
            while (
                i + run < len(tokens)
                and tokens[i + run].text.isalpha()
                and len(tokens[i + run].text) <= 2
            ):
                run += 1
            if run >= 3 and any(len(t.text) == 1 for t in tokens[i : i + run]):
                merged = run
        if merged:
            group = tokens[i : i + merged]
            healed.append(_Token("".join(t.text for t in group), group[0].x1, group[-1].x2))
            i += merged
        else:
            healed.append(tokens[i])
            i += 1
    return healed


@dataclass(slots=True)
class _Row:
    page_number: int
    blocks: list[OcrTextBlock] = field(default_factory=list)

    @property
    def raw_text(self) -> str:
        return " ".join(b.text for b in sorted(self.blocks, key=lambda b: b.row_left_x))

    @property
    def text(self) -> str:
        """The row's text with OCR-split words rejoined (see `_heal_tokens`)."""
        return " ".join(t.text for t in self.tokens())

    @property
    def block_ids(self) -> list[int]:
        return [b.block_id for b in sorted(self.blocks, key=lambda b: b.row_left_x)]

    @property
    def centre(self) -> float:
        return sum(b.row_centre_y for b in self.blocks) / len(self.blocks)

    @property
    def height(self) -> float:
        return min(b.row_height for b in self.blocks)

    def tokens(self) -> list[_Token]:
        """Whitespace tokens with x positions: per word on digital pages, interpolated by
        character offset inside OCR blocks."""
        tokens: list[_Token] = []
        for block in sorted(self.blocks, key=lambda b: b.row_left_x):
            words = block.text.split()
            spans = block.spans or ((block.text, block.bbox.x1, block.bbox.x2),)
            per_word = len(spans) == len(words) and all(
                s[0] == w for s, w in zip(spans, words, strict=True)
            )
            if per_word:
                tokens.extend(_Token(w, s[1], s[2]) for w, s in zip(words, spans, strict=True))
                continue
            for span_text, left, right in spans:
                length = max(1, len(span_text))
                width = max(0.0, right - left)
                for match in re.finditer(r"\S+", span_text):
                    tokens.append(
                        _Token(
                            match.group(),
                            left + width * match.start() / length,
                            left + width * match.end() / length,
                        )
                    )
        if " ".join(t.text for t in tokens).split() != self.raw_text.split():
            # Spans disagree with the text (should not happen): fall back to block extents.
            tokens = [
                _Token(w, b.bbox.x1, b.bbox.x2)
                for b in sorted(self.blocks, key=lambda b: b.row_left_x)
                for w in b.text.split()
            ]
        return _heal_tokens(tokens)


def group_rows(blocks: Sequence[OcrTextBlock]) -> list[_Row]:
    """Merge blocks that share a visual row (OCR often splits one row into segments)."""
    rows: list[_Row] = []
    by_page: dict[int, list[OcrTextBlock]] = {}
    for block in blocks:
        by_page.setdefault(block.page_number, []).append(block)
    for page_number in sorted(by_page):
        ordered = sorted(by_page[page_number], key=lambda b: (b.row_centre_y, b.row_left_x))
        page_rows: list[_Row] = []
        for block in ordered:
            centre = block.row_centre_y
            # Text height in the deskewed frame (the axis-aligned box of a tilted line is
            # taller than its glyphs); the smallest height in the row is the tolerance basis.
            height = block.row_height
            target = None
            for row in reversed(page_rows[-3:]):
                row_height = min(b.row_height for b in row.blocks)
                if abs(centre - row.centre) <= 0.5 * min(height, row_height):
                    target = row
                    break
            if target is None:
                target = _Row(page_number=page_number)
                page_rows.append(target)
            target.blocks.append(block)
        rows.extend(sorted(page_rows, key=lambda r: r.centre))
    return rows


def _match_roles(upper: str) -> list[tuple[int, int, Role]]:
    taken: list[tuple[int, int]] = []
    found: list[tuple[int, int, Role]] = []
    for role, pattern in _HEADER_PATTERNS:
        for match in pattern.finditer(upper):
            span = match.span()
            if span[0] == span[1] or any(span[0] < end and start < span[1] for start, end in taken):
                continue
            taken.append(span)
            found.append((span[0], span[1], role))
    return sorted(found)


def _normalise_roles(found: list[tuple[int, int, Role]]) -> list[tuple[int, int, Role]] | None:
    """Validate a header and fold adjacent duplicates. MRP is the price column when the
    header has no other price column. None when the row is not a table header."""
    roles = [role for _, _, role in found]
    if "price" not in roles and "mrp" in roles:
        found = [(s, e, "price" if r == "mrp" else r) for s, e, r in found]
        roles = [role for _, _, role in found]
    numeric = [r for r in roles if r not in _IGNORED_ROLES]
    if "total" not in numeric or not ({"qty", "price"} & set(numeric)) or len(numeric) < 2:
        return None
    folded: list[tuple[int, int, Role]] = []
    for start, end, role in found:
        if folded and folded[-1][2] == role and role not in _SUMMED_ROLES:
            folded[-1] = (folded[-1][0], end, role)  # "NET AMOUNT", "RATE PRICE"
        else:
            folded.append((start, end, role))
    return folded


def parse_header_roles(text: str) -> list[Role] | None:
    """Column roles of a table header in left-to-right order, or None if not a header."""
    folded = _normalise_roles(_match_roles(text.upper()))
    return [role for _, _, role in folded] if folded is not None else None


_Column = tuple[float, float, str]  # (x1, x2, role | "desc" | "skip") in the reading frame


@dataclass(frozen=True, slots=True)
class _Header:
    roles: list[Role]
    # Header cells left to right with their x extents, including the description column
    # ("desc") and unlabelled columns such as Batch or Expiry ("skip"). None when unknown.
    columns: list[_Column] | None
    page_number: int


# Unlabelled-role header words that start a column of their own, never the item name's.
_OTHER_COLUMN_LABEL_RE: Final = re.compile(
    r"^(?:MFR|MFG|MKT|MKTD|MANUFACTURER|COMPANY|BATCH|EXP|EXPIRY|PACK|PACKING|SCH|SCHEDULE"
    r"|LOT|BRAND)\b",
    re.IGNORECASE,
)


def _columns_separate(left: _Column, right: _Column) -> bool:
    """Neighbouring header cells: centres in order, overlapping (OCR box slack) by less than
    half the narrower cell."""
    if (left[0] + left[1]) / 2 >= (right[0] + right[1]) / 2:
        return False
    overlap = left[1] - right[0]
    narrower = min(left[1] - left[0], right[1] - right[0])
    return overlap <= 0 or overlap < 0.5 * narrower


def _parse_header(row: _Row) -> _Header | None:
    tokens = row.tokens()
    numbers = sum(
        1 for t in tokens if _NUMBER_TOKEN_RE.match(t.text) and any(c in t.text for c in ".,")
    )
    if numbers >= 1:  # "MRP Total 3612.7", "Total Amount: 300.00": a summary, not a header
        return None
    text = " ".join(t.text for t in tokens)
    folded = _normalise_roles(_match_roles(text.upper()))
    if folded is None:
        return None
    roles = [r for _, _, r in folded]
    offsets: list[tuple[int, int]] = []
    cursor = 0
    for token in tokens:
        offsets.append((cursor, cursor + len(token.text)))
        cursor += len(token.text) + 1
    columns: list[_Column] = []
    covered_ids: set[int] = set()
    for start, end, role in folded:
        covered = [
            i for i, (a, b) in enumerate(offsets) if a < end and start < b
        ]
        if not covered:
            return _Header(roles, None, row.page_number)
        covered_ids.update(covered)
        columns.append(
            (min(tokens[i].x1 for i in covered), max(tokens[i].x2 for i in covered), role)
        )
    # Unlabelled header words: the first run is the item-name column, later ones are
    # columns the audit does not read (Batch, Expiry, Pack ...).
    run: list[_Token] = []
    runs: list[list[_Token]] = []
    for i, token in enumerate(tokens):
        if i in covered_ids or not _LETTER_RE.search(token.text):
            if run:
                runs.append(run)
                run = []
            continue
        if run and _OTHER_COLUMN_LABEL_RE.match(token.text):
            runs.append(run)  # "ITEM NAME | MFR/MKT": the maker is not part of the name
            run = []
        run.append(token)
    if run:
        runs.append(run)
    for n, group in enumerate(runs):
        columns.append(
            (min(t.x1 for t in group), max(t.x2 for t in group), "desc" if n == 0 else "skip")
        )
    columns.sort(key=lambda c: c[0])
    role_x = [c[0] for c in columns if c[2] not in ("desc", "skip")]
    if role_x != sorted(role_x) or not all(
        _columns_separate(a, b) for a, b in itertools.pairwise(columns)
    ):
        return _Header(roles, None, row.page_number)
    if not any(c[2] == "desc" for c in columns):
        # No name column in the header: the name sits between the serial and first value.
        first = next(i for i, c in enumerate(columns) if c[2] != "serial")
        edge = columns[first - 1][1] if first > 0 else 0.0
        columns.insert(first, (edge, edge, "desc"))
    return _Header(roles, columns, row.page_number)


def _default_roles(count: int, tokens: Sequence[str]) -> list[Role]:
    has_percent = any(t.endswith("%") for t in tokens)
    if count >= 5:
        return ["qty", "price", "tax_rate", "tax_amount", "total"]
    if count == 4:
        return ["qty", "price", "tax_rate" if has_percent else "tax_amount", "total"]
    if count == 3:
        return ["qty", "price", "total"]
    if count == 2:
        first = tokens[0].replace(",", "")
        return ["price", "total"] if "." in first else ["qty", "total"]
    return ["total"]


def _column_bounds(columns: list[_Column]) -> list[tuple[float, float]]:
    """x ranges of the columns. Item names are left-aligned and run long, so the name column
    reaches up to the next header; other boundaries sit midway between header cells."""
    bounds: list[tuple[float, float]] = []
    for i, (_x1, x2, kind) in enumerate(columns):
        lo = bounds[-1][1] if bounds else float("-inf")
        if i + 1 == len(columns):
            hi = float("inf")
        elif kind == "desc":
            hi = max(x2, columns[i + 1][0] - 0.005)
        else:
            hi = (x2 + columns[i + 1][0]) / 2
        bounds.append((lo, max(lo, hi)))
    return bounds


@dataclass(slots=True)
class _ParsedRow:
    description: str
    mapped: dict[str, list[str]]  # role -> raw value tokens
    value_x: dict[str, float]  # role -> x centre of its (first) value
    first_value_x: float
    extra_rows: list[_Row] = field(default_factory=list)  # wrapped-name rows


_NO_TOTAL: Final = "no-total"


def _map_by_position(
    tokens: list[_Token], header: _Header
) -> tuple[list[_Token], list[tuple[Role, _Token]]] | str | None:
    """Assign tokens to header columns by x. Returns (description tokens, pairs); None when
    ambiguous; `_NO_TOTAL` when the row has values but nothing in the amount column (a
    wrapped continuation row, not an item)."""
    assert header.columns is not None
    columns = header.columns
    bounds = _column_bounds(columns)
    description: list[_Token] = []
    pairs: list[tuple[Role, _Token]] = []
    used: set[int] = set()
    for token in tokens:
        column = next(
            (i for i, (lo, hi) in enumerate(bounds) if lo <= token.x < hi), len(bounds) - 1
        )
        kind = columns[column][2]
        numeric = _NUMBER_TOKEN_RE.match(token.text) is not None
        if kind == "desc":
            description.append(token)
            continue
        if kind == "skip" or kind == "serial":
            continue
        if not numeric:
            if not pairs:
                description.append(token)  # a long name spilling past its column
            continue  # unit labels ("TAB", "Cr") under numeric columns are ignored
        if column in used and kind not in _SUMMED_ROLES:
            return None  # two numbers in one column: let positional mapping decide
        used.add(column)
        pairs.append((kind, token))  # type: ignore[arg-type]
    if pairs and not any(role == "total" for role, _ in pairs):
        return _NO_TOTAL
    if not description or not pairs:
        return None
    return description, pairs


def _map_by_order(
    tokens: list[_Token], header: _Header | None
) -> tuple[list[_Token], list[tuple[Role, _Token]]] | None:
    trailing: list[_Token] = []
    for token in reversed(tokens):
        if _NUMBER_TOKEN_RE.match(token.text):
            trailing.append(token)
        else:
            break
    trailing.reverse()
    if not trailing:
        return None
    numeric_roles = [r for r in header.roles if r != "serial"] if header else None
    take = min(len(numeric_roles), len(trailing)) if numeric_roles else min(5, len(trailing))
    values = trailing[len(trailing) - take :]
    roles: list[Role] = (
        numeric_roles[len(numeric_roles) - take :]
        if numeric_roles
        else _default_roles(take, [v.text for v in values])
    )
    return tokens[: len(tokens) - take], list(zip(roles, values, strict=True))


def _parse_item_row(row: _Row, header: _Header | None) -> _ParsedRow | None:
    if _NON_ITEM_RE.search(row.text):
        return None
    tokens = [t for t in row.tokens() if not _CURRENCY_TOKEN_RE.match(t.text)]
    if not tokens:
        return None

    numeric_count = sum(1 for t in tokens if _NUMBER_TOKEN_RE.match(t.text))
    mapping = None
    if header is not None and header.columns is not None:
        expected = len([r for r in header.roles if r != "serial"])
        by_position = _map_by_position(tokens, header)
        by_order = _map_by_order(tokens, header)
        # Positional order is exact when every column is filled; x alignment settles rows
        # with missing cells or numbers inside the description.
        if by_order is not None and len(by_order[1]) == expected and numeric_count == expected:
            mapping = by_order
        elif by_position == _NO_TOTAL:
            return None
        elif isinstance(by_position, tuple):
            mapping = by_position
        else:
            mapping = by_order
    else:
        mapping = _map_by_order(tokens, header)
    if mapping is None:
        return None
    description_tokens, pairs = mapping

    words = [t.text for t in description_tokens]
    if words and (
        _SERIAL_PREFIX_RE.match(words[0])
        or (header and header.roles[0] == "serial" and words[0].isdigit())
    ):
        words = words[1:]
    description = " ".join(words).strip(" -:|")
    if not _LETTER_RE.search(description):
        return None

    mapped: dict[str, list[str]] = {}
    value_x: dict[str, float] = {}
    for role, token in pairs:
        if role in _IGNORED_ROLES:
            continue
        if role == "tax_amount" and token.text.endswith("%"):
            role = "tax_rate"
        if role in mapped and role not in _SUMMED_ROLES:
            continue
        mapped.setdefault(role, []).append(token.text)
        value_x.setdefault(role, token.x)
    if "total" not in mapped:
        return None
    first_x = min((t.x1 for _, t in pairs), default=1.0)
    return _ParsedRow(description, mapped, value_x, first_x)


def _sum_values(values: list[str], *, percent: bool) -> str | None:
    total = Decimal("0")
    for value in values:
        try:
            total += clean_percent(value) if percent else (parse_money(value) or Decimal("0"))
        except ValueError:
            return None
    return f"{total.normalize():f}"


def _row_fields(parsed: _ParsedRow) -> dict[str, Any] | None:
    """The line's printed values. None for credit rows or unreadable numbers."""
    mapped = parsed.mapped
    quantity = mapped.get("qty", ["1"])[0]
    price = (mapped.get("price") or mapped.get("mrp") or [None])[0]
    total = mapped["total"][0]
    tax_rate = _sum_values(mapped["tax_rate"], percent=True) if "tax_rate" in mapped else None
    tax_amount = (
        _sum_values(mapped["tax_amount"], percent=False) if "tax_amount" in mapped else None
    )
    for value in (total, price, tax_amount, *mapped.get("tax_amount", [])):
        amount = parse_money(value) if value is not None else Decimal("0")
        if amount is None or amount < 0:
            return None  # unreadable, or a credit/discount row
    try:
        clean_quantity(quantity)
    except ValueError:
        return None  # free (0 qty) line or an unreadable quantity
    if "tax_rate" in mapped and tax_rate is None:
        return None
    return {
        "raw_description": parsed.description,
        "quantity": quantity,
        "unit_price": price,
        "tax_rate_applied": tax_rate,
        "tax_amount": tax_amount,
        "line_total": total,
    }


def _last_money(text: str) -> Decimal | None:
    for token in reversed(text.split()):
        if _NUMBER_TOKEN_RE.match(token) and not token.endswith("%"):
            amount = parse_money(token)
            if amount is not None:
                return amount
    return None


def _is_plain_total_row(text: str) -> bool:
    """A bottom-line row such as "Total", "Total Rs." or "MRP Total": only total words."""
    if not _PLAIN_TOTAL_RE.search(text):
        return False
    words = re.findall(r"[A-Za-z]+", text.upper())
    return bool(words) and all(word in _TOTAL_VOCABULARY for word in words)


def _first_match(rows: Sequence[_Row], pattern: re.Pattern[str]) -> str | None:
    for row in rows:
        match = pattern.search(row.text)
        if match:
            return match.group(1)
    return None


_CHROME_RE: Final = re.compile(
    r"\b(?:upload|download|sign\s*(?:in|up)|log\s*(?:in|out)|share|projects?|add\s+to|menu"
    r"|search|bookmarks?|refresh|settings|untitled)\b",
    re.IGNORECASE,
)
_ADDRESS_RE: Final = re.compile(
    r"\b(?:floor|plot|road|rd|street|lane|marg|nagar|sector|phase|colony|near|opp|building"
    r"|bldg|tower|block|district|dist)\b|\b\d{6}\b",
    re.IGNORECASE,
)
_SIGNATURE_VENDOR_RE: Final = re.compile(
    r"^\s*for\s+(.+?)\s*(?:\(?\s*authori[sz]ed\s+signat\w*.*)?$", re.IGNORECASE
)


def _mostly_letters(text: str) -> bool:
    visible = [c for c in text if not c.isspace()]
    return bool(visible) and sum(c.isalpha() for c in visible) / len(visible) >= 0.6


def _vendor(rows: Sequence[_Row]) -> str | None:
    """The business name, or None rather than a guess.

    1. a top row on page 1 that names a business (Hospital, Pharmacy, Pvt Ltd ...);
    2. the signature line at the foot ("For City Pharmacy  Authorised Signatory");
    3. one of the first rows, if it reads like a name (not an address, not app chrome).
    Screenshot chrome (URLs, "Upload", "Sign in") and address lines are never chosen.
    """
    candidates: list[str] = []
    for row in rows[:12]:
        if row.page_number != 1:
            break
        text = row.text.strip()
        if len(text) < 3 or not _LETTER_RE.search(text):
            continue
        if _NON_ITEM_RE.search(text) or _CHROME_RE.search(text):
            continue
        candidates.append(text)
    for text in candidates[:6]:
        if _BUSINESS_NAME_RE.search(text) and not _ADDRESS_RE.search(text):
            return text[:VENDOR_NAME_MAX]
    for row in reversed(rows):
        match = _SIGNATURE_VENDOR_RE.match(row.text)
        if match and _BUSINESS_NAME_RE.search(match.group(1)):
            return match.group(1).strip(" .,:-")[:VENDOR_NAME_MAX]
    for text in candidates[:3]:
        if not _ADDRESS_RE.search(text) and _mostly_letters(text):
            return text[:VENDOR_NAME_MAX]
    return None


def _invoice_date(rows: Sequence[_Row]) -> date | None:
    return parse_invoice_date(_first_match(rows, _DATE_RE))


def _currency(rows: Sequence[_Row]) -> str:
    for row in rows:
        match = _CURRENCY_HINT_RE.search(row.text)
        if match:
            return _CURRENCY_CODES.get(match.group(1).upper(), settings.DEFAULT_CURRENCY)
    return settings.DEFAULT_CURRENCY


@dataclass(slots=True)
class _OpenItem:
    """The last parsed item, kept so a wrapped name or number on the next row can join it."""

    row: _Row
    parsed: _ParsedRow


def _is_continuation(row: _Row, previous: _OpenItem) -> bool:
    """Whether a text-only row directly below an item is the rest of its wrapped name."""
    if row.page_number != previous.row.page_number:
        return False
    gap = row.centre - previous.row.centre
    if gap <= 0 or gap > 1.8 * max(previous.row.height, row.height, 1e-3):
        return False
    tokens = row.tokens()
    if not tokens or len(tokens) > 6 or not _LETTER_RE.search(row.text):
        return False
    if any(t.x2 > previous.parsed.first_value_x for t in tokens):
        return False  # reaches into the numeric columns: a row of its own
    return bool(
        _CONNECTOR_END_RE.search(previous.parsed.description)
        or _CONTINUATION_HINT_RE.search(row.text)
        or row.text[:1].islower()
    )


_WRAPPED_DECIMAL_RE: Final = re.compile(r"\(?₹?[\d,]*\d\.\d")


def _absorb_wrapped_row(row: _Row, previous: _OpenItem, header: _Header | None) -> bool:
    """A table row that wrapped across columns ("1 CARTRIDGE OF  SANOFI  110 AHA  6" under
    "LANTUS 100IU ... 144.4 ..."): name text joins the description, a one- or two-digit
    fragment completes a decimal cut short above it, other columns are ignored."""
    if header is None or header.columns is None or row.page_number != previous.row.page_number:
        return False
    gap = row.centre - previous.row.centre
    if gap <= 0 or gap > 1.8 * max(previous.row.height, row.height, 1e-3):
        return False
    if _NON_ITEM_RE.search(row.text):
        return False
    bounds = _column_bounds(header.columns)
    description: list[str] = []
    fragments: list[tuple[str, str]] = []
    other_columns = False
    for token in row.tokens():
        column = next(
            (i for i, (lo, hi) in enumerate(bounds) if lo <= token.x < hi), len(bounds) - 1
        )
        kind = header.columns[column][2]
        if kind == "desc":
            description.append(token.text)
            continue
        other_columns = True
        if re.fullmatch(r"\d{1,2}", token.text):
            fragments.append((kind, token.text))
    joined = False
    for kind, digits in fragments:
        values = previous.parsed.mapped.get(kind)
        if values and _WRAPPED_DECIMAL_RE.fullmatch(values[0]):
            values[0] += digits
            joined = True
    if description and (other_columns or joined or _CONNECTOR_END_RE.search(
        previous.parsed.description
    )):
        previous.parsed.description = f"{previous.parsed.description} {' '.join(description)}"
    elif not joined and not other_columns:
        return False
    previous.parsed.extra_rows.append(row)
    previous.row = row
    return True


def _join_wrapped_numbers(row: _Row, previous: _OpenItem) -> bool:
    """A numbers-only row under an item whose cell wrapped ("144.4" then "9" -> "144.49")."""
    if row.page_number != previous.row.page_number or _LETTER_RE.search(row.text):
        return False
    gap = row.centre - previous.row.centre
    if gap <= 0 or gap > 1.8 * max(previous.row.height, row.height, 1e-3):
        return False
    tokens = row.tokens()
    if not tokens or not all(re.fullmatch(r"\d{1,2}", t.text) for t in tokens):
        return False
    joined = False
    for token in tokens:
        role = min(
            previous.parsed.value_x,
            key=lambda r: abs(previous.parsed.value_x[r] - token.x),
            default=None,
        )
        if role is None or abs(previous.parsed.value_x[role] - token.x) > 0.06:
            continue
        values = previous.parsed.mapped[role]
        if re.fullmatch(r"\(?[₹]?[\d,]*\d\.\d", values[0]):
            values[0] = values[0] + token.text
            joined = True
    return joined


def extract_deterministic(blocks: Sequence[OcrTextBlock]) -> DocumentExtractionResult:
    """Offline table parser. Deterministic: the same blocks always give the same result."""
    rows = group_rows(blocks)
    blocks_by_id = {b.block_id: b for b in blocks}

    parsed_rows: list[tuple[_Row, _ParsedRow]] = []
    open_item: _OpenItem | None = None
    header: _Header | None = None
    stopped_pages: set[int] = set()
    payable: list[tuple[int, Decimal]] = []  # (strength, amount): 2 grand total, 1 plain
    # Where each page's item table starts: rows above it (letterhead, address, PIN code,
    # phone numbers) are never items.
    table_starts: dict[int, float] = {}
    for row in rows:
        if row.page_number not in table_starts and _parse_header(row) is not None:
            table_starts[row.page_number] = row.centre

    for row in rows:
        text = row.text
        grand = _GRAND_TOTAL_RE.search(text) is not None
        if grand or _is_plain_total_row(text) or _SUBTOTAL_RE.search(text):
            amount = _last_money(text)
            if _SUBTOTAL_RE.search(text) and not grand:
                open_item = None
                continue  # subtotals separate sections; items may follow
            if amount is not None:
                stopped_pages.add(row.page_number)
                if amount >= 0 and not _NOT_PAYABLE_TOTAL_RE.search(text):
                    payable.append((2 if grand else 1, amount))
                open_item = None
                continue
            if grand:
                continue

        parsed_header = _parse_header(row)
        if parsed_header is not None:
            header, open_item = parsed_header, None
            stopped_pages.discard(row.page_number)
            continue
        if row.page_number in stopped_pages:
            continue  # footer below the page's total, or a tax breakup table
        if _TAX_TABLE_RE.search(text):
            stopped_pages.add(row.page_number)
            open_item = None
            continue
        if header is not None and header.page_number > row.page_number:
            continue
        if row.centre < table_starts.get(row.page_number, -1.0):
            continue  # above the table header
        if header is None and _ADDRESS_RE.search(text):
            continue  # "Plot 14, Ring Road, Pune 411001": a PIN code is not an amount

        parsed = _parse_item_row(row, header)
        if parsed is None:
            if open_item is not None and (
                _join_wrapped_numbers(row, open_item)
                or _absorb_wrapped_row(row, open_item, header)
                or (
                    not _NON_ITEM_RE.search(text) and _is_continuation(row, open_item)
                    and _append_continuation(open_item, row)
                )
            ):
                continue
            open_item = None
            continue
        parsed_rows.append((row, parsed))
        open_item = _OpenItem(row=row, parsed=parsed)

    items: list[dict[str, Any]] = []
    for row, parsed in parsed_rows:
        fields = _row_fields(parsed)
        if fields is None:
            continue
        cited = list(row.block_ids)
        for extra in parsed.extra_rows:
            cited.extend(extra.block_ids)
        items.append(
            {
                **fields,
                "line_number": len(items) + 1,
                "page_number": row.page_number,
                "bbox": union_bbox(blocks_by_id, cited, row.page_number),
            }
        )

    if not items:
        raise ExtractionError(NO_ITEMS_MESSAGE)

    strongest = max((strength for strength, _ in payable), default=0)
    stated = next(
        (amount for strength, amount in reversed(payable) if strength == strongest), None
    )
    admission = _first_match(rows, _ADMISSION_DAYS_RE)
    invoice_number = _first_match(rows, _INVOICE_RE)
    return build_extraction(
        {
            "vendor_name": _vendor(rows),
            "invoice_number": invoice_number,
            "invoice_date": _invoice_date(rows),
            "currency": _currency(rows),
            "admission_days": admission,
            "stated_grand_total": stated,
            "items": items,
        }
    )


def _append_continuation(item: _OpenItem, row: _Row) -> bool:
    text = " ".join(t.text for t in row.tokens())
    item.parsed.description = f"{item.parsed.description} {text}".strip()
    item.parsed.extra_rows.append(row)
    item.row = row  # a further wrapped line is measured from this one
    return True


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------


async def extract_structured_bill(
    blocks: Sequence[OcrTextBlock],
    *,
    client: MessagesClient | None = None,
    use_llm: bool | None = None,
    fallback: bool | None = None,
) -> DocumentExtractionResult:
    """Turn OCR blocks into a validated bill.

    `use_llm` defaults to whether `ANTHROPIC_API_KEY` is set. Pass `client` to inject an
    `AsyncAnthropic`-compatible client (tests). `fallback` (default: on for the live API,
    off for an injected client) re-reads the bill with the deterministic parser when the
    Claude path fails, so an API outage or a malformed reply never fails the audit.
    """
    if not blocks:
        raise ExtractionError("No readable text was detected in this image or PDF.")
    llm = settings.llm_enabled if use_llm is None else use_llm
    if not llm:
        return extract_deterministic(blocks)
    use_fallback = (client is None) if fallback is None else fallback
    try:
        if client is not None:
            return await _extract_with_claude(blocks, client)
        return await _call_claude(blocks)
    except ExtractionError as exc:
        if not use_fallback:
            raise
        logger.warning("Claude extraction failed (%s); using the deterministic parser", exc)
        return extract_deterministic(blocks)


def describe_mode() -> str:
    return f"claude:{settings.CLAUDE_MODEL}" if settings.llm_enabled else "deterministic"


__all__ = [
    "EXTRACTION_TOOL",
    "NO_ITEMS_MESSAGE",
    "ExtractionError",
    "LlmBillPayload",
    "LlmLineCandidate",
    "build_extraction",
    "describe_mode",
    "extract_deterministic",
    "extract_structured_bill",
    "format_blocks_for_prompt",
    "group_rows",
    "parse_header_roles",
    "payload_to_extraction",
    "sanitize_bill_payload",
    "union_bbox",
]
