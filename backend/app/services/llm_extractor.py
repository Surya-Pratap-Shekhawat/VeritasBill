"""Structured extraction: positioned OCR blocks -> `DocumentExtractionResult`.

Two interchangeable back ends, selected by `settings.ANTHROPIC_API_KEY`:

* **Claude** (key set): one forced tool call, `submit_extracted_bill`. The tool payload is
  validated with Pydantic; on failure the exact validation error goes back to Claude as an
  `is_error` tool result and it tries again, up to 3 attempts in total.
* **Deterministic parser** (no key): rows are rebuilt from block geometry, a header row
  ("Qty / Rate / Amount") fixes the numeric column order, and trailing numbers are read
  into those columns. Offline, free and reproducible: tests and local runs use it.

In both modes the model or parser only *transcribes*. Numbers are copied as printed and
cleaned by the contract validators. Nothing here corrects a total or decides what is fair.
Bounding boxes are never taken from the model: each line's box is the deterministic union
of the OCR blocks it cites in `source_block_ids`.
"""

from __future__ import annotations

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
    BoundingBox,
    DocumentExtractionResult,
    clean_money,
    clean_percent,
    clean_quantity,
    parse_invoice_date,
)
from app.services.ocr_pipeline import OcrTextBlock

logger = logging.getLogger("veritas.extractor")

TOOL_NAME: Final = "submit_extracted_bill"
MAX_ATTEMPTS: Final = 3
MAX_OUTPUT_TOKENS: Final = 16000
REQUEST_TIMEOUT_S: Final = 120.0
_MONEY_QUANTUM: Final = Decimal("0.01")


class ExtractionError(RuntimeError):
    """No valid structured bill could be produced from the document text."""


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


def _derive_unit_price(line_total: str, quantity: str | None) -> str:
    """When no unit price is printed: the line total spread over the quantity.

    This is bookkeeping, not a judgement: with quantity 1 it is the line total itself.
    """
    total = clean_money(line_total)
    qty = clean_quantity(quantity) if quantity not in (None, "") else Decimal("1")
    return str((total / qty).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP))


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
    the model.
    """
    parsed = LlmBillPayload.model_validate(_stringify_numbers(payload))
    blocks_by_id = {b.block_id: b for b in blocks}
    unknown = sorted(
        {i for item in parsed.items for i in item.source_block_ids} - blocks_by_id.keys()
    )
    if unknown:
        raise ValueError(f"source_block_ids reference blocks that do not exist: {unknown}")

    items: list[dict[str, Any]] = []
    for item in parsed.items:
        unit_price = item.unit_price or _derive_unit_price(item.line_total, item.quantity)
        items.append(
            {
                "line_number": item.line_number,
                "page_number": item.page_number,
                "raw_description": item.raw_description,
                "quantity": item.quantity or "1",
                "unit_price": unit_price,
                "tax_rate_applied": item.tax_rate_applied,
                "tax_amount": item.tax_amount,
                "line_total": item.line_total,
                "bbox": union_bbox(blocks_by_id, item.source_block_ids, item.page_number),
            }
        )
    return DocumentExtractionResult.model_validate(
        {
            "vendor_name": parsed.vendor_name,
            "invoice_number": parsed.invoice_number,
            "invoice_date": parsed.invoice_date,
            "currency": parsed.currency,
            "admission_days": parsed.admission_days,
            "stated_grand_total": parsed.stated_grand_total,
            "items": items,
        }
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
                "description": "The bill's final payable total exactly as printed, or null.",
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
                            "description": "GST/tax percentage for this line, or null.",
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
- Return one item per billed line (medicine, test, procedure, room-day, part, labour).
- Copy every number exactly as printed, as a string. Never calculate, correct, round, \
convert or fill in numbers. If a column is not printed for a line, use null.
- Do not emit subtotal, tax-summary, discount, round-off or grand-total rows as items. Put \
the final payable total in stated_grand_total.
- source_block_ids must list the ids of every block containing that line's text, from the \
same page as page_number. Never invent coordinates.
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
        tool_use = next(
            (b for b in response.content if b.type == "tool_use" and b.name == TOOL_NAME), None
        )
        messages.append({"role": "assistant", "content": response.content})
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
            raise ExtractionError("Anthropic API rate limit reached; retry the job later") from exc
        except anthropic.APIStatusError as exc:
            raise ExtractionError(
                f"Anthropic API error {exc.status_code}: {exc.message}"
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise ExtractionError(f"cannot reach the Anthropic API: {exc}") from exc


# --------------------------------------------------------------------------------------
# Deterministic offline parser
# --------------------------------------------------------------------------------------

Role = Literal["serial", "qty", "price", "tax_rate", "tax_amount", "total"]

# Matched in this priority order; a later pattern cannot reuse an earlier match's span.
_HEADER_PATTERNS: Final[tuple[tuple[Role, re.Pattern[str]], ...]] = (
    ("tax_rate", re.compile(r"\b(?:GST|TAX|VAT)\s*(?:%|RATE\b)")),
    ("tax_amount", re.compile(r"\b(?:GST|TAX|VAT)(?:\s*(?:AMT|AMOUNT))?\b")),
    ("price", re.compile(r"\b(?:UNIT\s*PRICE|UNIT\s*RATE|RATE|PRICE|MRP)\b")),
    ("qty", re.compile(r"\b(?:QTY|QUANTITY|NOS|UNITS)\b")),
    ("total", re.compile(r"\b(?:AMOUNT|AMT|TOTAL|VALUE|NET)\b")),
    ("serial", re.compile(r"(?:\bS\.?\s?NO\b|\bSR\.?\s?NO\b|\bSL\.?\s?NO\b|#)")),
)

_NUMBER_TOKEN_RE: Final = re.compile(
    r"^\(?[+-]?(?:₹|RS\.?|INR)?\d[\d,]*(?:\.\d+)?(?:/-)?%?\)?$", re.IGNORECASE
)
_CURRENCY_TOKEN_RE: Final = re.compile(r"^(?:₹|RS\.?|INR|RUPEES)$", re.IGNORECASE)
_LETTER_RE: Final = re.compile(r"[A-Za-z]")
_SERIAL_PREFIX_RE: Final = re.compile(r"^\d{1,3}[.)]$")

_NON_ITEM_RE: Final = re.compile(
    r"\b(?:SUB\s*-?\s*TOTAL|TOTAL|GRAND|NET\s+(?:AMOUNT|PAYABLE)|AMOUNT\s+(?:PAYABLE|DUE|IN\s+WORDS)"
    r"|BALANCE|PAID|ADVANCE|DISCOUNT|ROUND(?:ING)?\s*OFF|CGST|SGST|IGST|GSTIN|INVOICE|BILL\s*NO"
    r"|RECEIPT\s*NO|DATE|PATIENT|UHID|DOCTOR|PHONE|MOBILE|EMAIL|ADDRESS|PAGE\s+\d|ADMITTED"
    r"|LENGTH\s+OF\s+STAY|THANK)\b",
    re.IGNORECASE,
)
_GRAND_TOTAL_RE: Final = re.compile(
    r"\b(?:GRAND\s+TOTAL|NET\s+(?:AMOUNT|PAYABLE|TOTAL)|AMOUNT\s+PAYABLE|TOTAL\s+(?:AMOUNT|PAYABLE|DUE)"
    r"|BILL\s+AMOUNT)\b",
    re.IGNORECASE,
)
_PLAIN_TOTAL_RE: Final = re.compile(r"\bTOTAL\b", re.IGNORECASE)
_SUBTOTAL_RE: Final = re.compile(r"\bSUB\s*-?\s*TOTAL\b", re.IGNORECASE)
_INVOICE_RE: Final = re.compile(
    r"\b(?:INVOICE|BILL|RECEIPT)\s*(?:NO|NUMBER|#)\.?\s*[:#-]?\s*([A-Z0-9][A-Z0-9/_-]*)",
    re.IGNORECASE,
)
_DATE_RE: Final = re.compile(
    r"\b(?:INVOICE\s+|BILL\s+)?DATE\s*[:-]?\s*(\d{1,4}[./-]\d{1,2}[./-]\d{1,4}"
    r"|\d{1,2}[\s-][A-Za-z]{3,9}[\s-]\d{2,4})",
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


@dataclass(slots=True)
class _Row:
    page_number: int
    blocks: list[OcrTextBlock] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(b.text for b in sorted(self.blocks, key=lambda b: b.row_left_x))

    @property
    def block_ids(self) -> list[int]:
        return [b.block_id for b in sorted(self.blocks, key=lambda b: b.row_left_x)]

    @property
    def centre(self) -> float:
        return sum(b.row_centre_y for b in self.blocks) / len(self.blocks)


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


def parse_header_roles(text: str) -> list[Role] | None:
    """Column roles of a table header in left-to-right order, or None if not a header."""
    upper = text.upper()
    taken: list[tuple[int, int]] = []
    found: list[tuple[int, Role]] = []
    for role, pattern in _HEADER_PATTERNS:
        for match in pattern.finditer(upper):
            span = match.span()
            if any(span[0] < end and start < span[1] for start, end in taken):
                continue
            taken.append(span)
            found.append((span[0], role))
    roles = [role for _, role in sorted(found)]
    numeric = [r for r in roles if r != "serial"]
    if "total" not in numeric or not ({"qty", "price"} & set(numeric)) or len(numeric) < 2:
        return None
    deduped: list[Role] = []
    for role in roles:
        if not deduped or deduped[-1] != role:
            deduped.append(role)
    return deduped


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


def _parse_item_row(row: _Row, header: list[Role] | None) -> dict[str, Any] | None:
    tokens = [t for t in row.text.split() if not _CURRENCY_TOKEN_RE.match(t)]
    if not tokens or _NON_ITEM_RE.search(row.text):
        return None

    trailing: list[str] = []
    for token in reversed(tokens):
        if _NUMBER_TOKEN_RE.match(token):
            trailing.append(token)
        else:
            break
    trailing.reverse()
    if not trailing:
        return None

    numeric_roles = [r for r in header if r != "serial"] if header else None
    take = min(len(numeric_roles), len(trailing)) if numeric_roles else min(5, len(trailing))
    values = trailing[len(trailing) - take :]
    roles = numeric_roles[len(numeric_roles) - take :] if numeric_roles else _default_roles(
        take, values
    )

    description_tokens = tokens[: len(tokens) - take]
    if description_tokens and (
        _SERIAL_PREFIX_RE.match(description_tokens[0])
        or (header and header[0] == "serial" and description_tokens[0].isdigit())
    ):
        description_tokens = description_tokens[1:]
    description = " ".join(description_tokens).strip(" -:|")
    if not _LETTER_RE.search(description):
        return None

    mapped: dict[str, str] = {}
    for role, value in zip(roles, values, strict=True):
        if role == "tax_amount" and value.endswith("%"):
            role = "tax_rate"
        mapped.setdefault(role, value)
    if "total" not in mapped:
        return None

    try:
        quantity = mapped.get("qty", "1")
        clean_quantity(quantity)
        price = mapped.get("price") or _derive_unit_price(mapped["total"], quantity)
        clean_money(price)
        clean_money(mapped["total"])
        if "tax_rate" in mapped:
            clean_percent(mapped["tax_rate"])
    except ValueError:
        return None
    return {
        "raw_description": description,
        "quantity": quantity,
        "unit_price": price,
        "tax_rate_applied": mapped.get("tax_rate"),
        "tax_amount": mapped.get("tax_amount"),
        "line_total": mapped["total"],
    }


def _last_money(text: str) -> Decimal | None:
    for token in reversed(text.split()):
        if _NUMBER_TOKEN_RE.match(token) and not token.endswith("%"):
            try:
                return clean_money(token)
            except ValueError:
                continue
    return None


def _first_match(rows: Sequence[_Row], pattern: re.Pattern[str]) -> str | None:
    for row in rows:
        match = pattern.search(row.text)
        if match:
            return match.group(1)
    return None


def _vendor(rows: Sequence[_Row]) -> str | None:
    for row in rows:
        if row.page_number != 1:
            break
        text = row.text.strip()
        if _LETTER_RE.search(text) and not _NON_ITEM_RE.search(text) and len(text) >= 3:
            return text[:255]
    return None


def _invoice_date(rows: Sequence[_Row]) -> date | None:
    raw = _first_match(rows, _DATE_RE)
    if raw is None:
        return None
    try:
        return parse_invoice_date(raw)
    except ValueError:
        return None


def _currency(rows: Sequence[_Row]) -> str:
    for row in rows:
        match = _CURRENCY_HINT_RE.search(row.text)
        if match:
            return _CURRENCY_CODES.get(match.group(1).upper(), settings.DEFAULT_CURRENCY)
    return settings.DEFAULT_CURRENCY


def extract_deterministic(blocks: Sequence[OcrTextBlock]) -> DocumentExtractionResult:
    """Offline table parser. Deterministic: the same blocks always give the same result."""
    rows = group_rows(blocks)
    blocks_by_id = {b.block_id: b for b in blocks}

    items: list[dict[str, Any]] = []
    header: list[Role] | None = None
    header_page: int | None = None
    stopped_pages: set[int] = set()
    grand_total: Decimal | None = None
    plain_total: Decimal | None = None

    for row in rows:
        text = row.text
        if _GRAND_TOTAL_RE.search(text):
            amount = _last_money(text)
            if amount is not None:
                grand_total = amount
                stopped_pages.add(row.page_number)
            continue
        if _PLAIN_TOTAL_RE.search(text) and not _SUBTOTAL_RE.search(text):
            amount = _last_money(text)
            if amount is not None and parse_header_roles(text) is None:
                plain_total = amount
                stopped_pages.add(row.page_number)
                continue

        roles = parse_header_roles(text)
        if roles is not None:
            header, header_page = roles, row.page_number
            continue
        if row.page_number in stopped_pages:
            continue  # footer area below the page's total
        if header is not None and header_page is not None and header_page > row.page_number:
            continue

        parsed = _parse_item_row(row, header)
        if parsed is None:
            continue
        items.append(
            {
                **parsed,
                "line_number": len(items) + 1,
                "page_number": row.page_number,
                "bbox": union_bbox(blocks_by_id, row.block_ids, row.page_number),
            }
        )

    if not items:
        raise ExtractionError("no billed line items with amounts could be read from the document")

    admission = _first_match(rows, _ADMISSION_DAYS_RE)
    invoice_number = _first_match(rows, _INVOICE_RE)
    return DocumentExtractionResult.model_validate(
        {
            "vendor_name": _vendor(rows),
            "invoice_number": invoice_number[:128] if invoice_number else None,
            "invoice_date": _invoice_date(rows),
            "currency": _currency(rows),
            "admission_days": int(admission) if admission and int(admission) >= 1 else None,
            "stated_grand_total": grand_total if grand_total is not None else plain_total,
            "items": items,
        }
    )


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------


async def extract_structured_bill(
    blocks: Sequence[OcrTextBlock],
    *,
    client: MessagesClient | None = None,
    use_llm: bool | None = None,
) -> DocumentExtractionResult:
    """Turn OCR blocks into a validated bill.

    `use_llm` defaults to whether `ANTHROPIC_API_KEY` is set. Pass `client` to inject an
    `AsyncAnthropic`-compatible client (tests).
    """
    if not blocks:
        raise ExtractionError("the document contains no readable text")
    llm = settings.llm_enabled if use_llm is None else use_llm
    if not llm:
        return extract_deterministic(blocks)
    if client is not None:
        return await _extract_with_claude(blocks, client)
    return await _call_claude(blocks)


def describe_mode() -> str:
    return f"claude:{settings.CLAUDE_MODEL}" if settings.llm_enabled else "deterministic"


__all__ = [
    "EXTRACTION_TOOL",
    "ExtractionError",
    "LlmBillPayload",
    "LlmLineCandidate",
    "describe_mode",
    "extract_deterministic",
    "extract_structured_bill",
    "format_blocks_for_prompt",
    "group_rows",
    "parse_header_roles",
    "payload_to_extraction",
    "union_bbox",
]

