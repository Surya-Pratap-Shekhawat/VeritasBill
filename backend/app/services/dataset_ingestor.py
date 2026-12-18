"""CSV importer for reference rate schedules (NPPA, CGHS, OEM labour lists ...).

Pure parsing: bytes in, `CatalogEntry` rows plus rejected rows out. No database access; the
CLI `python -m app.scripts.import_reference_csv` upserts the accepted rows with the same code
path as the built-in seed.

Accepted input, as exported by spreadsheets and government portals:

* UTF-8 (with or without a BOM), falling back to Latin-1;
* `,`, `;` or tab delimited (detected from the header row);
* money with currency glyphs and grouping (`₹1,25,000.50`, `Rs. 400/-`, `$12.50`);
* blank rows (skipped) and garbage rows (rejected with a reason, never fatal).

Columns (header names are case-insensitive; common synonyms accepted):

    sku_code, canonical_name, category, unit_of_measure, ceiling_price,
    expected_tax_rate, regulatory_source, aliases, is_bundled_item

`aliases` are separated by `|`. A ceiling or tax rate that is missing, negative, NaN or
infinite rejects the row: a wrong ceiling would make every later audit wrong.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Final

from app.data.reference_catalog import CatalogEntry
from app.models.forensics import ItemCategory, UnitOfMeasure
from app.schemas.contracts import clean_percent, parse_money, sanitize_text

MAX_CSV_BYTES: Final = 25 * 1024 * 1024
MAX_ROWS: Final = 100_000
DEFAULT_SOURCE: Final = "CUSTOM_IMPORT"

SKU_MAX: Final = 64
NAME_MAX: Final = 255
SOURCE_MAX: Final = 128
ALIAS_MAX: Final = 255
MAX_ALIASES: Final = 50

_SKU_RE: Final = re.compile(r"^[A-Z0-9][A-Z0-9._/-]*$")
_TRUE: Final = frozenset({"1", "true", "yes", "y", "t", "bundled"})
_FALSE: Final = frozenset({"", "0", "false", "no", "n", "f"})

# Canonical column -> accepted header spellings (normalised: lower case, [^a-z0-9] -> "_").
_COLUMN_SYNONYMS: Final[Mapping[str, tuple[str, ...]]] = {
    "sku_code": ("sku_code", "sku", "code", "item_code"),
    "canonical_name": ("canonical_name", "name", "item_name", "description", "item"),
    "category": ("category", "type", "item_category"),
    "unit_of_measure": ("unit_of_measure", "unit", "uom", "per"),
    "ceiling_price": ("ceiling_price", "ceiling", "price", "rate", "max_price", "ceiling_rs"),
    "expected_tax_rate": ("expected_tax_rate", "tax_rate", "gst", "gst_rate", "tax"),
    "regulatory_source": ("regulatory_source", "source", "schedule", "notification"),
    "aliases": ("aliases", "alias", "brands", "synonyms"),
    "is_bundled_item": ("is_bundled_item", "bundled", "is_bundled"),
}
_REQUIRED: Final = ("sku_code", "canonical_name", "category", "ceiling_price", "expected_tax_rate")


class IngestError(ValueError):
    """The file as a whole cannot be read (too large, no header, missing columns)."""


@dataclass(frozen=True, slots=True)
class RejectedRow:
    line: int  # 1-based line number in the file (the header is line 1)
    reason: str
    raw: dict[str, str]


@dataclass(slots=True)
class IngestResult:
    entries: list[CatalogEntry] = field(default_factory=list)
    rejected_rows: list[RejectedRow] = field(default_factory=list)
    blank_rows: int = 0
    encoding: str = "utf-8"
    delimiter: str = ","


def _decode(data: bytes) -> tuple[str, str]:
    try:
        return data.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def _detect_delimiter(header_line: str) -> str:
    counts = {d: header_line.count(d) for d in (",", ";", "\t")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] > 0 else ","


def _normalise_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or name.strip().lower()


def _map_columns(header: list[str]) -> dict[str, int]:
    normalised = [_normalise_header(h) for h in header]
    mapping: dict[str, int] = {}
    for column, synonyms in _COLUMN_SYNONYMS.items():
        for synonym in synonyms:
            key = synonym.strip("_")
            if key in normalised:
                mapping[column] = normalised.index(key)
                break
    missing = [c for c in _REQUIRED if c not in mapping]
    if missing:
        raise IngestError(f"the CSV header is missing required column(s): {', '.join(missing)}")
    return mapping


def _enum_value[E: (ItemCategory, UnitOfMeasure)](enum: type[E], raw: str) -> E | None:
    token = re.sub(r"[^A-Z0-9]+", "_", raw.strip().upper()).strip("_")
    aliases = {"LABOUR": "AUTO_LABOR", "LABOR": "AUTO_LABOR", "PART": "AUTO_PART",
               "PARTS": "AUTO_PART", "AUTO_LABOUR": "AUTO_LABOR", "MEDICINE": "PHARMACY",
               "DRUG": "PHARMACY", "TABLET": "TAB", "TABLETS": "TAB", "PIECE": "UNIT",
               "EACH": "UNIT", "NOS": "UNIT", "BED_DAY": "DAY", "HR": "HOUR"}
    token = aliases.get(token, token)
    try:
        return enum(token)
    except ValueError:
        return None


def _parse_row(cells: dict[str, str], seen: set[str]) -> CatalogEntry | str:
    """A catalogue entry, or the reason the row is rejected."""
    sku = (sanitize_text(cells.get("sku_code"), 200) or "").upper().replace(" ", "-")
    if not sku:
        return "sku_code is empty"
    if len(sku) > SKU_MAX or not _SKU_RE.match(sku):
        return f"sku_code {sku[:40]!r} is not a valid code (A-Z, 0-9, . _ / -; max {SKU_MAX})"
    if sku in seen:
        return f"duplicate sku_code {sku}"

    name = sanitize_text(cells.get("canonical_name"), NAME_MAX)
    if not name or not re.search(r"[^\W_]", name):
        return "canonical_name is empty"

    category = _enum_value(ItemCategory, cells.get("category", ""))
    if category is None:
        return f"unknown category {cells.get('category', '')!r}"

    unit_raw = cells.get("unit_of_measure", "")
    unit = _enum_value(UnitOfMeasure, unit_raw) if unit_raw.strip() else UnitOfMeasure.UNIT
    if unit is None:
        return f"unknown unit_of_measure {unit_raw!r}"

    price_raw = cells.get("ceiling_price", "")
    price = parse_money(price_raw)
    if price is None:
        return f"ceiling_price {price_raw!r} is not a valid amount"
    if price < 0:
        return f"ceiling_price {price_raw!r} is negative"

    rate_raw = cells.get("expected_tax_rate", "")
    try:
        rate = clean_percent(rate_raw)
    except (ValueError, ArithmeticError):
        return f"expected_tax_rate {rate_raw!r} is not a valid percentage"
    if not Decimal("0") <= rate <= Decimal("100"):
        return f"expected_tax_rate {rate_raw!r} must be between 0 and 100"

    source = sanitize_text(cells.get("regulatory_source"), SOURCE_MAX) or DEFAULT_SOURCE

    aliases: list[str] = []
    for part in (cells.get("aliases") or "").split("|"):
        alias = sanitize_text(part, ALIAS_MAX)
        if alias and alias.casefold() != name.casefold() and alias not in aliases:
            aliases.append(alias)
    aliases = aliases[:MAX_ALIASES]

    bundled_raw = (cells.get("is_bundled_item") or "").strip().lower()
    if bundled_raw in _TRUE:
        bundled = True
    elif bundled_raw in _FALSE:
        bundled = False
    else:
        return f"is_bundled_item {bundled_raw!r} is not yes/no"

    try:
        return CatalogEntry(
            sku_code=sku,
            canonical_name=name,
            category=category,
            unit_of_measure=unit,
            ceiling_price=price,
            expected_tax_rate=rate,
            regulatory_source=source,
            aliases=tuple(aliases),
            is_bundled_item=bundled,
        )
    except (TypeError, ValueError) as exc:
        return str(exc)


def parse_reference_csv(data: bytes) -> IngestResult:
    """Parse a reference-schedule CSV. Raises `IngestError` only for file-level problems."""
    if len(data) > MAX_CSV_BYTES:
        raise IngestError(f"the CSV is larger than {MAX_CSV_BYTES // (1024 * 1024)} MB")
    text, encoding = _decode(data)
    text = text.replace("\x00", "")
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    if not first_line:
        raise IngestError("the CSV is empty")
    delimiter = _detect_delimiter(first_line)
    result = IngestResult(encoding=encoding, delimiter=delimiter)

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header: list[str] | None = None
    mapping: dict[str, int] = {}
    seen: set[str] = set()
    try:
        for row in reader:
            line = reader.line_num
            if not any(cell.strip() for cell in row):
                if header is not None:
                    result.blank_rows += 1
                continue
            if header is None:
                header = row
                mapping = _map_columns(header)
                continue
            if len(result.entries) + len(result.rejected_rows) >= MAX_ROWS:
                raise IngestError(f"the CSV has more than {MAX_ROWS} rows")
            cells = {
                column: (row[index] if index < len(row) else "")
                for column, index in mapping.items()
            }
            raw = {header[i] if i < len(header) else f"col{i + 1}": v for i, v in enumerate(row)}
            parsed = _parse_row(cells, seen)
            if isinstance(parsed, str):
                result.rejected_rows.append(RejectedRow(line=line, reason=parsed, raw=raw))
            else:
                seen.add(parsed.sku_code)
                result.entries.append(parsed)
    except csv.Error as exc:
        raise IngestError(f"the CSV is malformed near line {reader.line_num}: {exc}") from exc
    if header is None:
        raise IngestError("the CSV has no header row")
    return result


def load_reference_csv(path: str | Path) -> IngestResult:
    """Read and parse a CSV file, enforcing the size limit before reading it."""
    file = Path(path)
    if not file.is_file():
        raise IngestError(f"{file.name}: no such file")
    if file.stat().st_size > MAX_CSV_BYTES:
        raise IngestError(f"the CSV is larger than {MAX_CSV_BYTES // (1024 * 1024)} MB")
    return parse_reference_csv(file.read_bytes())


__all__ = [
    "MAX_CSV_BYTES",
    "IngestError",
    "IngestResult",
    "RejectedRow",
    "load_reference_csv",
    "parse_reference_csv",
]
