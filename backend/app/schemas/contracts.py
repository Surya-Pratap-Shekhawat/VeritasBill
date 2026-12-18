"""Pydantic v2 data contracts that tolerate dirty data.

These contracts are the boundary between untrusted extraction output (OCR/LLM) and the
deterministic core. They clean and normalise numbers and **never** do forensic arithmetic.
Overcharge, tax and total checks live in `app.forensics`.

Numeric cleaning rules:
* `CleanDecimal`:          strict money. Strips currency glyphs/tokens, grouping commas,
                           whitespace and a trailing "/-". Rejects NaN/Infinity.
                           Quantizes to 0.01 (ROUND_HALF_UP).
* `OptionalCleanDecimal`:  money that defaults to zero. Blank/"-"/"N/A"/"nil" -> Decimal("0.00").
* `NullableCleanDecimal`:  money that may be unknown. Blank/"-"/"N/A"/"nil" -> None.
* `CleanPercent` / `NullableCleanPercent`: tax rates. Also strip a trailing "%".
* `CleanQuantity`:         strips unit suffixes ("2 nos"), quantizes to 0.001, enforces > 0.
"""

from __future__ import annotations

import math
import re
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from app.models.forensics import (
    ItemCategory,
    JobStatus,
    MatchMethod,
    RuleCode,
    Severity,
    UnitOfMeasure,
)

# --------------------------------------------------------------------------------------
# Numeric limits (mirror PostgreSQL column precision)
# --------------------------------------------------------------------------------------

MONEY_QUANTUM: Final = Decimal("0.01")
QUANTITY_QUANTUM: Final = Decimal("0.001")
CONFIDENCE_QUANTUM: Final = Decimal("0.0001")
ZERO_MONEY: Final = Decimal("0.00")

MONEY_MAX_ABS: Final = Decimal("9999999999.99")  # Numeric(12, 2)
QUANTITY_MAX: Final = Decimal("9999999.999")  # Numeric(10, 3)
PERCENT_MAX_ABS: Final = Decimal("999.99")  # Numeric(5, 2)

BBOX_MIN_SPAN: Final = 0.002

# Placeholders OCR/LLMs emit for "no value". Compared after strip + casefold.
NULL_TOKENS: Final = frozenset({"", "-", "--", "—", "–", "n/a", "na", "nil", "none", "null"})

_NON_FINITE_TOKENS: Final = frozenset(
    {"nan", "+nan", "-nan", "snan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}
)
_TRAILING_SLASH_DASH_RE: Final = re.compile(r"/\s*[-=]\s*$")
# Accounting credit/debit suffixes: "180.55 Cr" is a credit (negative), "180.55 Dr" a debit.
_CREDIT_SUFFIX_RE: Final = re.compile(r"\s*\b(cr|dr)\.?\s*$", re.IGNORECASE)
# OCR often reads the rupee glyph as "?" (or a stray "/") right before the digits.
_MISREAD_SYMBOL_PREFIX_RE: Final = re.compile(r"^[?/]+(?=\s*[\d.(])")
_CURRENCY_TOKEN_RE: Final = re.compile(r"(?i)rs\.?|inr|usd|eur|gbp|[₹$€£]")
_CONTROL_CHARS_RE: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏  ﻿]")
_WHITESPACE_RE: Final = re.compile(r"\s+")
_PLAIN_NUMBER_RE: Final = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_QUANTITY_RE: Final = re.compile(
    r"^(?:[x×]\s*)?(?P<num>[+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?P<unit>[^\W\d_][\w.()/\s-]*)?$",
    re.IGNORECASE,
)
_LEADING_INT_RE: Final = re.compile(r"^\s*(\d+)")


# --------------------------------------------------------------------------------------
# Low-level parsing helpers
# --------------------------------------------------------------------------------------


def _is_null_token(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip().casefold() in NULL_TOKENS)


def _parse_numeric_string(raw: str, *, strip_percent: bool = False) -> Decimal:
    s = raw.strip()
    if len(s) > 64:  # no real amount is this long; never feed huge strings to Decimal
        raise ValueError(f"cannot parse {raw[:24]!r}... as a number")
    if s.casefold() in _NON_FINITE_TOKENS:
        raise ValueError(f"non-finite value {raw!r} is not allowed")
    s = _TRAILING_SLASH_DASH_RE.sub("", s)
    negative = False
    suffix = _CREDIT_SUFFIX_RE.search(s)
    if suffix is not None:
        negative = suffix.group(1).casefold() == "cr"
        s = s[: suffix.start()]
    if strip_percent:
        s = s.rstrip().removesuffix("%")
    s = _CURRENCY_TOKEN_RE.sub("", s).strip()
    s = _MISREAD_SYMBOL_PREFIX_RE.sub("", s)
    s = _WHITESPACE_RE.sub("", s.replace(",", ""))

    if len(s) >= 2 and s.startswith("(") and s.endswith(")"):  # accounting negative "(1,250.00)"
        negative, s = True, s[1:-1]
    if len(s) >= 2 and s.endswith("-") and not s.startswith(("-", "+")):  # "180.55-"
        negative, s = True, s[:-1]
    if s.startswith("-") and negative:  # "-180.55 Cr" is still a single negative
        s = s[1:]

    if s.casefold() in _NON_FINITE_TOKENS:
        raise ValueError(f"non-finite value {raw!r} is not allowed")
    if not s:
        raise ValueError(f"no numeric content in {raw!r}")
    if not _PLAIN_NUMBER_RE.fullmatch(s):
        raise ValueError(f"cannot parse {raw!r} as a number")

    value = Decimal(s)
    return -value if negative else value


def _coerce_to_decimal(value: Any, *, strip_percent: bool = False) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("booleans are not numeric amounts")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite value (NaN/Infinity) is not allowed")
        result = Decimal(repr(value))  # shortest round-trip repr, never binary expansion
    elif isinstance(value, str):
        result = _parse_numeric_string(value, strip_percent=strip_percent)
    else:
        raise ValueError(f"unsupported numeric type {type(value).__name__}")

    if not result.is_finite():
        raise ValueError("non-finite value (NaN/Infinity) is not allowed")
    return result


def _quantize(value: Decimal, quantum: Decimal, max_abs: Decimal, label: str) -> Decimal:
    if abs(value) > max_abs:
        raise ValueError(f"{label} {value} exceeds the storable maximum {max_abs}")
    try:
        result = value.quantize(quantum, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"{label} {value} cannot be quantized to {quantum}") from exc
    if abs(result) > max_abs:
        raise ValueError(f"{label} {result} exceeds the storable maximum {max_abs}")
    return abs(result) if result == 0 else result  # normalise -0.00 -> 0.00


def clean_money(value: Any) -> Decimal:
    return _quantize(_coerce_to_decimal(value), MONEY_QUANTUM, MONEY_MAX_ABS, "amount")


def parse_money(raw: Any) -> Decimal | None:
    """Best-effort money parse that never raises: the cleaned `Decimal`, or None.

    Handles lakh and international grouping (`1,25,000.50`, `1,250.50`), currency glyphs and
    codes (`₹`, `Rs.`, `INR`, `$`, `USD`, OCR-misread `?`), a trailing `/-`, spaces around the
    decimal point, and accounting negatives (`-180.55`, `(180.55)`, `180.55 Cr`, `180.55-`).
    Placeholders, NaN/Infinity and amounts beyond `Numeric(12, 2)` give None.
    """
    if _is_null_token(raw):
        return None
    try:
        return clean_money(raw)
    except (ValueError, ArithmeticError):
        return None


def sanitize_text(value: Any, max_length: int) -> str | None:
    """Strip control/zero-width characters, collapse whitespace and clamp to `max_length`."""
    if value is None:
        return None
    text = _CONTROL_CHARS_RE.sub(" ", str(value))
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if not text:
        return None
    return text[:max_length].rstrip()


def clean_money_or_zero(value: Any) -> Decimal:
    return ZERO_MONEY if _is_null_token(value) else clean_money(value)


def clean_money_or_none(value: Any) -> Decimal | None:
    return None if _is_null_token(value) else clean_money(value)


def clean_percent(value: Any) -> Decimal:
    parsed = _coerce_to_decimal(value, strip_percent=True)
    return _quantize(parsed, MONEY_QUANTUM, PERCENT_MAX_ABS, "percentage")


def clean_percent_or_none(value: Any) -> Decimal | None:
    return None if _is_null_token(value) else clean_percent(value)


def clean_quantity(value: Any) -> Decimal:
    if isinstance(value, str):
        raw = value
        compact = raw.strip().replace(",", "")
        if compact.casefold() in _NON_FINITE_TOKENS:
            raise ValueError(f"non-finite quantity {raw!r} is not allowed")
        match = _QUANTITY_RE.fullmatch(compact)
        if match is None:
            raise ValueError(f"cannot parse {raw!r} as a quantity")
        parsed = Decimal(match.group("num"))
    else:
        parsed = _coerce_to_decimal(value)

    result = _quantize(parsed, QUANTITY_QUANTUM, QUANTITY_MAX, "quantity")
    if result <= 0:
        raise ValueError(f"quantity must be > 0 (got {result})")
    return result


def clean_confidence(value: Any) -> Decimal:
    result = _quantize(_coerce_to_decimal(value), CONFIDENCE_QUANTUM, Decimal("1"), "confidence")
    if result < 0:
        raise ValueError(f"confidence must be within [0, 1] (got {result})")
    return result


def _nullable(fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
    def wrapper(value: Any) -> Any:
        return None if _is_null_token(value) else fn(value)

    return wrapper


# --------------------------------------------------------------------------------------
# Reusable annotated types
# --------------------------------------------------------------------------------------

CleanDecimal = Annotated[Decimal, BeforeValidator(clean_money)]
OptionalCleanDecimal = Annotated[Decimal, BeforeValidator(clean_money_or_zero)]
NullableCleanDecimal = Annotated[Decimal | None, BeforeValidator(clean_money_or_none)]
CleanPercent = Annotated[Decimal, BeforeValidator(clean_percent)]
NullableCleanPercent = Annotated[Decimal | None, BeforeValidator(clean_percent_or_none)]
CleanQuantity = Annotated[Decimal, BeforeValidator(clean_quantity)]
Confidence = Annotated[Decimal, BeforeValidator(clean_confidence)]
NullableConfidence = Annotated[Decimal | None, BeforeValidator(_nullable(clean_confidence))]


# --------------------------------------------------------------------------------------
# Base contract
# --------------------------------------------------------------------------------------


class ContractModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True)


def _blank_to_none(value: Any) -> Any:
    return None if _is_null_token(value) else value


_DATE_FORMATS: Final = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d.%m.%y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d-%b-%y",
    "%d %b %y",
    "%d %B %Y",
    "%d-%B-%Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%d %b, %Y",
    "%d %B, %Y",
    "%Y/%m/%d",
    "%Y.%m.%d",
)
# A time printed after the date ("12/08/2021 10:30 AM", "2026-03-10T09:15:00").
_TRAILING_TIME_RE: Final = re.compile(
    r"(?:[ T]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\s*(?:[AP]\.?M\.?)?(?:Z|[+-]\d{2}:?\d{2})?)$",
    re.IGNORECASE,
)
_MIN_INVOICE_YEAR: Final = 1990
_MAX_INVOICE_YEAR: Final = 2100


def parse_invoice_date(value: Any) -> date | None:
    """Parse common invoice date layouts; None when the text is not a real date.

    Ambiguous numeric dates are read **day-first** (`DD-MM-YYYY`, `DD/MM/YY`), as on Indian
    bills. ISO `YYYY-MM-DD` and month names (`Aug 12, 2021`, `12 Aug 2021`) are understood.
    An impossible date (`31/02/2026`), an implausible year or unreadable text gives None, so a
    bad date never rejects an otherwise valid bill.
    """
    if _is_null_token(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = _WHITESPACE_RE.sub(" ", value.strip())[:64].rstrip(".,")
    text = _TRAILING_TIME_RE.sub("", text).strip()
    parsed: date | None = None
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).date()
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text).date()
        except ValueError:
            return None
    if not _MIN_INVOICE_YEAR <= parsed.year <= _MAX_INVOICE_YEAR:
        return None
    return parsed


# --------------------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------------------


def _fix_axis(lo: float, hi: float) -> tuple[float, float]:
    if hi < lo:
        lo, hi = hi, lo
    if hi - lo < BBOX_MIN_SPAN:
        hi = lo + BBOX_MIN_SPAN
        if hi > 1.0:
            hi, lo = 1.0, 1.0 - BBOX_MIN_SPAN
    return round(lo, 6), round(hi, 6)


class BoundingBox(ContractModel):
    """A box in page coordinates normalised to [0, 1]. The origin is the top-left of the page."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    x1: float
    y1: float
    x2: float
    y2: float

    @model_validator(mode="before")
    @classmethod
    def _clamp_and_repair(cls, data: Any) -> Any:
        keys = ("x1", "y1", "x2", "y2")
        if isinstance(data, list | tuple):
            if len(data) != 4:
                raise ValueError("bbox sequence must hold exactly 4 coordinates [x1, y1, x2, y2]")
            data = dict(zip(keys, data, strict=True))
        elif not isinstance(data, Mapping) and all(hasattr(data, k) for k in keys):
            data = {k: getattr(data, k) for k in keys}
        if not isinstance(data, Mapping):
            return data

        coords: dict[str, float] = {}
        for key in keys:
            raw = data.get(key)
            if raw is None or isinstance(raw, bool):
                raise ValueError(f"bbox coordinate {key} is missing or invalid")
            try:
                number = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"bbox coordinate {key}={raw!r} is not numeric") from exc
            if not math.isfinite(number):
                raise ValueError(f"bbox coordinate {key} must be finite")
            coords[key] = min(max(number, 0.0), 1.0)

        x1, x2 = _fix_axis(coords["x1"], coords["x2"])
        y1, y2 = _fix_axis(coords["y1"], coords["y2"])
        return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}

    @model_validator(mode="after")
    def _assert_geometry(self) -> BoundingBox:
        for value in (self.x1, self.y1, self.x2, self.y2):
            if not 0.0 <= value <= 1.0:
                raise ValueError("bbox coordinates must lie within [0, 1]")
        if self.x2 <= self.x1 or self.y2 <= self.y1:
            raise ValueError("bbox must have positive width and height")
        return self

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1


# --------------------------------------------------------------------------------------
# Extraction contracts (OCR/LLM -> deterministic core)
# --------------------------------------------------------------------------------------


class RawExtractedItem(ContractModel):
    line_number: int = Field(ge=1)
    page_number: int = Field(default=1, ge=1)
    raw_description: str = Field(min_length=1)
    quantity: CleanQuantity
    unit_price: CleanDecimal = Field(ge=Decimal("0.00"))
    tax_rate_applied: NullableCleanPercent = Field(default=None, ge=Decimal("0"), le=Decimal("100"))
    tax_amount: OptionalCleanDecimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    line_total: CleanDecimal = Field(ge=Decimal("0.00"))
    bbox: BoundingBox | None = None

    @field_validator("raw_description", mode="before")
    @classmethod
    def _collapse_whitespace(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        return _WHITESPACE_RE.sub(" ", _CONTROL_CHARS_RE.sub(" ", value)).strip()


class DocumentExtractionResult(ContractModel):
    vendor_name: str | None = Field(default=None, max_length=255)
    invoice_number: str | None = Field(default=None, max_length=128)
    invoice_date: date | None = None
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    admission_days: int | None = Field(default=None, ge=1)
    # None when the bill prints no grand total (common on pharmacy receipts).
    stated_grand_total: NullableCleanDecimal = Field(default=None, ge=Decimal("0.00"))
    items: list[RawExtractedItem] = Field(min_length=1)

    @field_validator("vendor_name", "invoice_number", mode="before")
    @classmethod
    def _blank_strings_to_none(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("invoice_date", mode="before")
    @classmethod
    def _parse_date(cls, value: Any) -> date | None:
        return parse_invoice_date(value)

    @field_validator("currency", mode="before")
    @classmethod
    def _normalise_currency(cls, value: Any) -> Any:
        if _is_null_token(value):
            return "INR"
        if not isinstance(value, str):
            return value
        token = value.strip().upper().rstrip(".")
        return {"₹": "INR", "RS": "INR", "$": "USD", "€": "EUR", "£": "GBP"}.get(token, token)

    @field_validator("admission_days", mode="before")
    @classmethod
    def _parse_admission_days(cls, value: Any) -> Any:
        if _is_null_token(value):
            return None
        if isinstance(value, str):
            match = _LEADING_INT_RE.match(value)  # "3 days" -> 3
            if match is None:
                raise ValueError(f"cannot parse admission_days from {value!r}")
            return int(match.group(1))
        return value

    @model_validator(mode="after")
    def _unique_line_positions(self) -> DocumentExtractionResult:
        counts = Counter((item.page_number, item.line_number) for item in self.items)
        duplicates = sorted(pos for pos, n in counts.items() if n > 1)
        if duplicates:
            listed = ", ".join(f"page {p} line {ln}" for p, ln in duplicates)
            raise ValueError(f"duplicate (page_number, line_number) positions: {listed}")
        return self


# --------------------------------------------------------------------------------------
# Downstream contracts (rule engine + frontend audit inspector)
# --------------------------------------------------------------------------------------


class ReferenceItemOut(ContractModel):
    id: uuid.UUID
    sku_code: str
    canonical_name: str
    aliases: list[str] = Field(default_factory=list)
    category: ItemCategory
    unit_of_measure: UnitOfMeasure
    ceiling_price: CleanDecimal = Field(ge=Decimal("0.00"))
    expected_tax_rate: CleanPercent = Field(ge=Decimal("0"), le=Decimal("100"))
    regulatory_source: str
    is_bundled_item: bool = False


class ResolvedLineItem(ContractModel):
    """An extracted line item after entity resolution. This is the rule engine's input.

    Built from an ORM `ExtractedLineItem` with `from_attributes`. Eager-load the
    `matched_reference` relationship (e.g. `selectinload`) before validating under AsyncSession.
    """

    id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    line_number: int = Field(ge=1)
    page_number: int = Field(default=1, ge=1)
    raw_description: str = Field(min_length=1)
    quantity: CleanQuantity
    unit_price: CleanDecimal = Field(ge=Decimal("0.00"))
    tax_rate_applied: NullableCleanPercent = Field(default=None, ge=Decimal("0"), le=Decimal("100"))
    tax_amount: OptionalCleanDecimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"))
    line_total: CleanDecimal = Field(ge=Decimal("0.00"))
    bbox: BoundingBox | None = None
    matched_reference_id: uuid.UUID | None = None
    match_confidence: NullableConfidence = None
    match_method: MatchMethod | None = None
    reference: ReferenceItemOut | None = Field(
        default=None, validation_alias=AliasChoices("reference", "matched_reference")
    )
    # Set by the entity resolver. `effective_ceiling_price` is the reference ceiling scaled to
    # the billed pack (e.g. a "1x10" strip of a per-TAB item = 10 x ceiling). Both default to
    # None, so an ORM `ExtractedLineItem` (which has neither attribute) still validates.
    unit_of_measure: str | None = None
    effective_ceiling_price: NullableCleanDecimal = Field(default=None, ge=Decimal("0.00"))

    @model_validator(mode="after")
    def _match_consistency(self) -> ResolvedLineItem:
        if self.match_method is MatchMethod.UNMATCHED and self.matched_reference_id is not None:
            raise ValueError("an UNMATCHED line item cannot carry matched_reference_id")
        if self.reference is not None:
            if self.matched_reference_id is None:
                self.matched_reference_id = self.reference.id
            elif self.matched_reference_id != self.reference.id:
                raise ValueError("matched_reference_id does not match the embedded reference")
        return self

    @property
    def is_matched(self) -> bool:
        return self.matched_reference_id is not None

    # Read-only views of the embedded reference, used by the deterministic rule engine.
    # Each is None when no reference is embedded.

    @property
    def category(self) -> ItemCategory | None:
        return self.reference.category if self.reference is not None else None

    @property
    def ceiling_price(self) -> Decimal | None:
        return self.reference.ceiling_price if self.reference is not None else None

    @property
    def expected_tax_rate(self) -> Decimal | None:
        return self.reference.expected_tax_rate if self.reference is not None else None

    @property
    def regulatory_source(self) -> str | None:
        return self.reference.regulatory_source if self.reference is not None else None

    @property
    def is_bundled_item(self) -> bool:
        return self.reference.is_bundled_item if self.reference is not None else False

    @property
    def resolved_unit_of_measure(self) -> str | None:
        """`unit_of_measure` as set by the resolver, else the embedded reference's unit."""
        if self.unit_of_measure is not None:
            return self.unit_of_measure
        return self.reference.unit_of_measure.value if self.reference is not None else None


class RuleFindingOut(ContractModel):
    """A deterministic rule-engine finding, ready to persist or render."""

    id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    line_item_id: uuid.UUID | None = None
    rule_code: RuleCode
    severity: Severity
    # Bill position of the offending line. Both are None for document-level findings
    # (e.g. GRAND_TOTAL_MISMATCH). Not persisted: `line_item_id` links stored rows.
    line_number: int | None = Field(default=None, ge=1)
    page_number: int | None = Field(default=None, ge=1)
    billed_amount: CleanDecimal = Field(ge=Decimal("0.00"))
    fair_amount: CleanDecimal = Field(ge=Decimal("0.00"))
    overcharge_delta: CleanDecimal
    explanation: str = Field(min_length=1)
    citation: str | None = Field(default=None, max_length=255)
    created_at: datetime | None = None

    @model_validator(mode="after")
    def _delta_is_consistent(self) -> RuleFindingOut:
        # A definitional identity check, not a forensic decision.
        expected = self.billed_amount - self.fair_amount
        if self.overcharge_delta != expected:
            raise ValueError(
                f"overcharge_delta {self.overcharge_delta} != "
                f"billed_amount - fair_amount ({expected})"
            )
        return self


class AuditSummary(ContractModel):
    total_line_items: int = Field(ge=0)
    matched_line_items: int = Field(ge=0)
    unmatched_line_items: int = Field(ge=0)
    critical_findings: int = Field(ge=0)
    warning_findings: int = Field(ge=0)
    info_findings: int = Field(ge=0)


class JobAcceptedResponse(ContractModel):
    """Returned immediately after upload. Processing continues asynchronously."""

    job_id: uuid.UUID = Field(validation_alias=AliasChoices("job_id", "id"))
    status: JobStatus = JobStatus.QUEUED
    current_stage: str = "UPLOADED"
    file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    filename: str


class JobProgressEvent(ContractModel):
    """Payload of one Server-Sent Event on the job progress stream."""

    job_id: uuid.UUID
    status: JobStatus
    current_stage: str
    progress_pct: int = Field(default=0, ge=0, le=100)
    message: str | None = None
    error_message: str | None = None
    emitted_at: datetime


class AuditReportResponse(ContractModel):
    """The full audit report for the frontend audit inspector."""

    job_id: uuid.UUID = Field(validation_alias=AliasChoices("job_id", "id"))
    status: JobStatus
    current_stage: str
    filename: str
    file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    admission_days: int | None = Field(default=None, ge=1)
    error_message: str | None = None
    stated_grand_total: NullableCleanDecimal = None
    total_billed: NullableCleanDecimal = None
    total_verified_fair: NullableCleanDecimal = None
    total_overcharge: NullableCleanDecimal = None
    line_items: list[ResolvedLineItem] = Field(default_factory=list)
    findings: list[RuleFindingOut] = Field(default_factory=list)
    line_verdicts: list[LineAuditVerdict] = Field(default_factory=list)
    total_pages: int | None = Field(default=None, ge=1)
    file_mime_type: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def summary(self) -> AuditSummary:
        matched = sum(1 for item in self.line_items if item.is_matched)
        severities = Counter(f.severity for f in self.findings)
        return AuditSummary(
            total_line_items=len(self.line_items),
            matched_line_items=matched,
            unmatched_line_items=len(self.line_items) - matched,
            critical_findings=severities[Severity.CRITICAL],
            warning_findings=severities[Severity.WARNING],
            info_findings=severities[Severity.INFO],
        )


# --------------------------------------------------------------------------------------
# Forensic engine output (Step 3)
# --------------------------------------------------------------------------------------


class LineAuditVerdict(ContractModel):
    """The single canonical verdict for one line. Overlapping findings are never summed."""

    line_number: int = Field(ge=1)
    page_number: int = Field(default=1, ge=1)
    status: Literal["CRITICAL", "WARNING", "VERIFIED", "UNMATCHED"]
    billed_line_total: CleanDecimal = Field(ge=Decimal("0.00"))
    fair_line_total: CleanDecimal = Field(ge=Decimal("0.00"))
    overcharge_delta: CleanDecimal = Field(ge=Decimal("0.00"))
    rule_codes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _identity(self) -> LineAuditVerdict:
        if self.fair_line_total > self.billed_line_total:
            raise ValueError("fair_line_total cannot exceed billed_line_total")
        if self.overcharge_delta != self.billed_line_total - self.fair_line_total:
            raise ValueError("overcharge_delta must equal billed_line_total - fair_line_total")
        return self


class ForensicAuditResult(ContractModel):
    """Document-level audit outcome. Always satisfies fair + overcharge == billed."""

    total_billed: CleanDecimal = Field(ge=Decimal("0.00"))
    total_verified_fair: CleanDecimal = Field(ge=Decimal("0.00"))
    total_overcharge: CleanDecimal = Field(ge=Decimal("0.00"))
    findings: list[RuleFindingOut] = Field(default_factory=list)
    line_verdicts: list[LineAuditVerdict] = Field(default_factory=list)

    @model_validator(mode="after")
    def _conservation(self) -> ForensicAuditResult:
        if self.total_verified_fair + self.total_overcharge != self.total_billed:
            raise ValueError(
                f"total_verified_fair ({self.total_verified_fair}) + total_overcharge "
                f"({self.total_overcharge}) != total_billed ({self.total_billed})"
            )
        return self


# --------------------------------------------------------------------------------------
# API envelopes (Step 4)
# --------------------------------------------------------------------------------------


class JobUploadResponse(ContractModel):
    """Upload result. `cached=True` means an identical earlier upload is being reused."""

    job_id: uuid.UUID
    status: JobStatus
    cached: bool = False
    file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    filename: str


class JobSummary(ContractModel):
    """One row of the recent-jobs sidebar."""

    job_id: uuid.UUID = Field(validation_alias=AliasChoices("job_id", "id"))
    filename: str
    status: JobStatus
    current_stage: str
    currency: str
    vendor_name: str | None = None
    invoice_number: str | None = None
    admission_days: int | None = None
    error_message: str | None = None
    total_billed: NullableCleanDecimal = None
    total_overcharge: NullableCleanDecimal = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# --------------------------------------------------------------------------------------
# Step 6: dispute dossier and reference RRF lab
# --------------------------------------------------------------------------------------


class DisputeLetterResponse(ContractModel):
    """A billing-dispute notice built deterministically from a completed audit."""

    job_id: uuid.UUID
    subject: str = Field(min_length=1)
    letter_markdown: str = Field(min_length=1)
    total_disputed: CleanDecimal = Field(ge=Decimal("0.00"))
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    citations: list[str] = Field(default_factory=list)
    # "claude" only when the caller asked for the optional prose polish, an API key is set and
    # the polished summary kept every number of the deterministic one.
    summary_source: Literal["deterministic", "claude"] = "deterministic"


class ReferenceMatchRequest(ContractModel):
    raw_description: str = Field(min_length=1, max_length=500)
    category_hint: ItemCategory | None = None

    @field_validator("category_hint", mode="before")
    @classmethod
    def _blank_hint_to_none(cls, value: Any) -> Any:
        return _blank_to_none(value)


class ResolverCandidateOut(ContractModel):
    """One Tier-2 candidate as scored by the hybrid resolver (for the RRF lab)."""

    rank: int = Field(ge=1)
    sku_code: str
    canonical_name: str
    category: ItemCategory
    unit_of_measure: UnitOfMeasure
    lexical_rank: int | None = None
    vector_rank: int | None = None
    lexical_similarity: Decimal | None = None
    vector_similarity: Decimal | None = None
    rrf_score: Decimal
    fused_score: Decimal
    evidence: Decimal
    dosage_conflict: bool = False
    category_boosted: bool = False


class ReferenceMatchResponse(ContractModel):
    """How the resolver read one raw description, and what it matched."""

    raw_description: str
    cleaned_query: str
    expanded_query: str
    dosage_tokens: list[str] = Field(default_factory=list)
    pack_multiplier: int = Field(ge=1)
    match: ResolvedLineItem
    confidence_threshold: Confidence
    candidates: list[ResolverCandidateOut] = Field(default_factory=list)


AuditReportResponse.model_rebuild()
