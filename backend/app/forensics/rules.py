"""Deterministic forensic rules.

Every rule is a pure function: same `ResolvedLineItem`s and document metadata in, same
`RuleFindingOut`s out. No I/O, no models, no clocks, no randomness, and **no float**. All
money is `Decimal`, rounded `ROUND_HALF_UP` to 0.01.

Each finding carries `billed_amount`, `fair_amount` and `overcharge_delta = billed - fair`
*as seen by that rule alone*. Findings on the same line can overlap (an overpriced line can
also be over-taxed), so their deltas must never be summed. `app.forensics.engine` computes
the single canonical fair value per line.

Rule codes and severities:
    ARITHMETIC_MISMATCH     CRITICAL  line_total exceeds qty x price (+ tax)
    PRICE_CEILING_EXCEEDED  CRITICAL  unit price above the regulated ceiling
    TAX_SLAB_VIOLATION      WARNING   GST rate above the item's statutory slab
    UNBUNDLED_CONSUMABLE    WARNING   routine consumable billed separately during a stay
    DUPLICATE_CHARGE        CRITICAL  the same charge billed twice
    DURATION_ANOMALY        CRITICAL  more bed-days billed than the admission lasted
    GRAND_TOTAL_MISMATCH    CRITICAL  bottom line padded above the sum of the lines
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Final, Literal

from app.models.forensics import ItemCategory, RuleCode, Severity
from app.schemas.contracts import ResolvedLineItem, RuleFindingOut

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------

ZERO: Final = Decimal("0.00")
HUNDRED: Final = Decimal("100")
MONEY_QUANTUM: Final = Decimal("0.01")

ARITHMETIC_TOLERANCE: Final = Decimal("0.05")
CEILING_TOLERANCE: Final = Decimal("0.01")
TAX_RATE_TOLERANCE: Final = Decimal("0.50")
TAX_DELTA_MIN: Final = Decimal("0.05")
GRAND_TOTAL_TOLERANCE: Final = Decimal("1.00")

DAY_UNIT: Final = "DAY"

# 56th GST Council: medicines (HSN 3003/3004), dressings (3005/3006) and medical devices
# (9018-9022) moved from 12% to 5% for supplies on or after 22 Sept 2025. A bill dated
# before that may still lawfully carry 12% on those lines.
GST_RATE_REFORM_DATE: Final = date(2025, 9, 22)
REFORMED_GST_RATE: Final = Decimal("5.00")
LEGACY_GST_RATE: Final = Decimal("12.00")
GST_REFORM_CATEGORIES: Final = frozenset({ItemCategory.PHARMACY, ItemCategory.CONSUMABLE})
STRICT_DUPLICATE_CATEGORIES: Final = frozenset(
    {ItemCategory.DIAGNOSTIC, ItemCategory.PROCEDURE, ItemCategory.AUTO_LABOR}
)
DISPENSE_DUPLICATE_CATEGORIES: Final = frozenset(
    {ItemCategory.PHARMACY, ItemCategory.CONSUMABLE, ItemCategory.AUTO_PART}
)

INVOICE_ARITHMETIC_CITATION: Final = "Invoice arithmetic: quantity x unit price (+ tax)"
BUNDLING_CITATION: Final = (
    "Bundled-consumables norm: routine clinical consumables are included in "
    "procedure/room charges"
)
DURATION_CITATION: Final = "Admission record: billed bed-days vs. admission_days"
GRAND_TOTAL_CITATION: Final = "Invoice arithmetic: grand total vs. sum of line totals"

Convention = Literal["EXCLUSIVE", "INCLUSIVE"]


# --------------------------------------------------------------------------------------
# Shared deterministic helpers (also used by the engine)
# --------------------------------------------------------------------------------------


def money(value: Decimal) -> Decimal:
    """Quantise to 0.01 with ROUND_HALF_UP and normalise -0.00 to 0.00."""
    result = value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    return abs(result) if result == 0 else result


def fmt(amount: Decimal, currency: str) -> str:
    return f"{currency} {money(amount):,.2f}"


def fmt_rate(rate: Decimal) -> str:
    return f"{rate.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)}%"


def line_key(item: ResolvedLineItem) -> tuple[int, int]:
    return (item.page_number, item.line_number)


def line_label(item: ResolvedLineItem) -> str:
    return f"Line {item.line_number} (page {item.page_number}) '{item.raw_description}'"


def gross_amount(item: ResolvedLineItem) -> Decimal:
    """quantity x unit_price, unrounded."""
    return item.quantity * item.unit_price


def expected_exclusive(item: ResolvedLineItem) -> Decimal:
    """Tax-exclusive convention: qty x price + tax."""
    return money(gross_amount(item) + item.tax_amount)


def expected_inclusive(item: ResolvedLineItem) -> Decimal:
    """Tax-inclusive (MRP) convention: qty x price, tax already inside the price."""
    return money(gross_amount(item))


def billing_convention(item: ResolvedLineItem) -> Convention:
    """Which convention the line's total follows. Untaxed lines count as INCLUSIVE."""
    if item.tax_amount <= 0:
        return "INCLUSIVE"
    excl_gap = abs(item.line_total - expected_exclusive(item))
    incl_gap = abs(item.line_total - expected_inclusive(item))
    return "EXCLUSIVE" if excl_gap <= incl_gap else "INCLUSIVE"


def arithmetic_expected_total(item: ResolvedLineItem) -> Decimal:
    """The arithmetically correct line total under the line's own convention."""
    excl, incl = expected_exclusive(item), expected_inclusive(item)
    if item.tax_amount > 0 and abs(item.line_total - excl) < abs(item.line_total - incl):
        return excl
    return incl


def taxable_base(item: ResolvedLineItem) -> Decimal:
    """The pre-tax value of the line.

    Exclusive lines: qty x price. Inclusive (MRP) lines with a stated tax: qty x price - tax,
    because the tax is already inside the price.
    """
    gross = money(gross_amount(item))
    if billing_convention(item) == "INCLUSIVE" and item.tax_amount > 0:
        return max(ZERO, gross - item.tax_amount)
    return gross


def applied_tax_rate(item: ResolvedLineItem) -> Decimal | None:
    """The GST rate the bill applied: stated, else inferred from tax_amount / taxable base."""
    if item.tax_rate_applied is not None:
        return item.tax_rate_applied
    base = taxable_base(item)
    if item.tax_amount > 0 and base > 0:
        return money(item.tax_amount / base * HUNDRED)
    return None


def statutory_tax_rate(item: ResolvedLineItem, invoice_date: date | None = None) -> Decimal | None:
    """The highest GST rate the law allowed on this line on the invoice date.

    The catalogue holds the current slab. For medicines and medical consumables now at 5%,
    a bill dated before `GST_RATE_REFORM_DATE` was still lawfully taxed at 12%. Without a
    date the current slab applies.
    """
    expected = item.expected_tax_rate
    if (
        expected is not None
        and invoice_date is not None
        and invoice_date < GST_RATE_REFORM_DATE
        and item.category in GST_REFORM_CATEGORIES
        and expected == REFORMED_GST_RATE
    ):
        return LEGACY_GST_RATE
    return expected


def ceiling_for(item: ResolvedLineItem) -> Decimal | None:
    """The per-billed-unit ceiling: pack-scaled if the resolver set one, else the reference's."""
    if item.matched_reference_id is None:
        return None
    if item.effective_ceiling_price is not None:
        return item.effective_ceiling_price
    return item.ceiling_price


@dataclass(frozen=True, slots=True)
class DayAllocation:
    item: ResolvedLineItem
    excess_days: Decimal
    delta: Decimal


def allocate_excess_days(
    items: Sequence[ResolvedLineItem], admission_days: int | None
) -> tuple[Decimal, list[DayAllocation]]:
    """Attribute bed-days billed beyond the admission to the priciest DAY lines first.

    Returns (total_billed_days, allocations). The excess goes to the highest unit price
    (the worst case for the patient). If that line holds fewer days than the excess, the
    remainder moves on to the next-priciest line. Ties go to the earlier line.
    """
    day_items = [i for i in items if i.resolved_unit_of_measure == DAY_UNIT]
    total_days = sum((i.quantity for i in day_items), Decimal("0"))
    if admission_days is None or admission_days < 1 or total_days <= Decimal(admission_days):
        return total_days, []

    remaining = total_days - Decimal(admission_days)
    allocations: list[DayAllocation] = []
    for item in sorted(day_items, key=lambda i: (-i.unit_price, i.page_number, i.line_number)):
        if remaining <= 0:
            break
        days = min(remaining, item.quantity)
        delta = min(money(days * item.unit_price), item.line_total)
        allocations.append(DayAllocation(item=item, excess_days=days, delta=delta))
        remaining -= days
    return total_days, allocations


def _finding(
    rule_code: RuleCode,
    severity: Severity,
    item: ResolvedLineItem | None,
    billed: Decimal,
    fair: Decimal,
    explanation: str,
    citation: str | None,
) -> RuleFindingOut:
    billed, fair = money(billed), money(fair)
    return RuleFindingOut(
        line_item_id=item.id if item is not None else None,
        line_number=item.line_number if item is not None else None,
        page_number=item.page_number if item is not None else None,
        rule_code=rule_code,
        severity=severity,
        billed_amount=billed,
        fair_amount=fair,
        overcharge_delta=billed - fair,
        explanation=explanation,
        citation=citation[:255] if citation else None,
    )


def _reference_citation(item: ResolvedLineItem) -> str | None:
    if item.reference is None:
        return None
    return f"{item.reference.regulatory_source} | SKU {item.reference.sku_code}"


# --------------------------------------------------------------------------------------
# 1. ARITHMETIC_MISMATCH
# --------------------------------------------------------------------------------------


def check_arithmetic_mismatches(
    items: Sequence[ResolvedLineItem], currency: str
) -> list[RuleFindingOut]:
    """Line totals larger than qty x price (+ tax) under either billing convention.

    A tax-inclusive MRP receipt (2 x 100 = 200, tax 21.43 shown for information) matches the
    inclusive convention and is not flagged.
    """
    findings: list[RuleFindingOut] = []
    for item in items:
        excl, incl = expected_exclusive(item), expected_inclusive(item)
        exceeds = item.line_total > min(excl, incl) + ARITHMETIC_TOLERANCE
        off_excl = abs(item.line_total - excl) > ARITHMETIC_TOLERANCE
        off_incl = abs(item.line_total - incl) > ARITHMETIC_TOLERANCE
        if not (exceeds and off_excl and off_incl):
            continue
        true_expected = arithmetic_expected_total(item)
        if item.line_total <= true_expected:
            continue
        if true_expected == excl and item.tax_amount > 0:
            formula = (
                f"{item.quantity.normalize():f} x {fmt(item.unit_price, currency)} + tax "
                f"{fmt(item.tax_amount, currency)} = {fmt(true_expected, currency)}"
            )
        else:
            formula = (
                f"{item.quantity.normalize():f} x {fmt(item.unit_price, currency)} = "
                f"{fmt(true_expected, currency)}"
            )
        findings.append(
            _finding(
                RuleCode.ARITHMETIC_MISMATCH,
                Severity.CRITICAL,
                item,
                billed=item.line_total,
                fair=true_expected,
                explanation=(
                    f"{line_label(item)} is totalled at {fmt(item.line_total, currency)}, "
                    f"but {formula}. The line is overstated by "
                    f"{fmt(item.line_total - true_expected, currency)}."
                ),
                citation=INVOICE_ARITHMETIC_CITATION,
            )
        )
    return findings


# --------------------------------------------------------------------------------------
# 2. PRICE_CEILING_EXCEEDED
# --------------------------------------------------------------------------------------


def check_price_ceilings(
    items: Sequence[ResolvedLineItem], currency: str
) -> list[RuleFindingOut]:
    findings: list[RuleFindingOut] = []
    for item in items:
        ceiling = ceiling_for(item)
        if ceiling is None or item.unit_price <= ceiling + CEILING_TOLERANCE:
            continue
        listed_base = money(item.quantity * item.unit_price)
        # What was actually charged before tax: a discount or coupon printed on the line
        # (line total below qty x price) counts, so a line discounted to or below the
        # ceiling value is not an overcharge.
        tax_inside = item.tax_amount if billing_convention(item) == "EXCLUSIVE" else ZERO
        billed_base = min(listed_base, max(ZERO, item.line_total - tax_inside))
        fair_base = money(item.quantity * ceiling)
        if billed_base <= fair_base:
            continue
        discounted = " after the discount shown on the bill" if billed_base < listed_base else ""
        unit = item.resolved_unit_of_measure or "unit"
        findings.append(
            _finding(
                RuleCode.PRICE_CEILING_EXCEEDED,
                Severity.CRITICAL,
                item,
                billed=billed_base,
                fair=fair_base,
                explanation=(
                    f"{line_label(item)} is billed at {fmt(item.unit_price, currency)} per "
                    f"billed {unit}, above the regulated ceiling of "
                    f"{fmt(ceiling, currency)} for '{_canonical(item)}' "
                    f"({item.regulatory_source}). Over {item.quantity.normalize():f} unit(s): "
                    f"billed {fmt(billed_base, currency)}{discounted} vs. ceiling value "
                    f"{fmt(fair_base, currency)}."
                ),
                citation=_reference_citation(item),
            )
        )
    return findings


# --------------------------------------------------------------------------------------
# 3. TAX_SLAB_VIOLATION
# --------------------------------------------------------------------------------------


def check_tax_slabs(
    items: Sequence[ResolvedLineItem], currency: str, invoice_date: date | None = None
) -> list[RuleFindingOut]:
    """GST above the item's statutory slab on the invoice date (see `statutory_tax_rate`)."""
    findings: list[RuleFindingOut] = []
    for item in items:
        expected_rate = statutory_tax_rate(item, invoice_date)
        if item.matched_reference_id is None or expected_rate is None:
            continue
        applied = applied_tax_rate(item)
        if applied is None or applied <= expected_rate + TAX_RATE_TOLERANCE:
            continue
        base = taxable_base(item)
        actual_tax = item.tax_amount if item.tax_amount > 0 else money(base * applied / HUNDRED)
        expected_tax = money(base * expected_rate / HUNDRED)
        delta = max(ZERO, actual_tax - expected_tax)
        if delta <= TAX_DELTA_MIN:
            continue
        findings.append(
            _finding(
                RuleCode.TAX_SLAB_VIOLATION,
                Severity.WARNING,
                item,
                billed=actual_tax,
                fair=expected_tax,
                explanation=(
                    f"{line_label(item)} carries GST at {fmt_rate(applied)}, but "
                    f"'{_canonical(item)}' belongs to the {fmt_rate(expected_rate)} slab "
                    f"({item.regulatory_source}). On a taxable value of "
                    f"{fmt(base, currency)} the tax should be {fmt(expected_tax, currency)}, "
                    f"not {fmt(actual_tax, currency)}."
                ),
                citation=_reference_citation(item),
            )
        )
    return findings


# --------------------------------------------------------------------------------------
# 4. UNBUNDLED_CONSUMABLE
# --------------------------------------------------------------------------------------


def has_clinical_context(
    items: Sequence[ResolvedLineItem], admission_days: int | None
) -> bool:
    """True for an inpatient stay or a bill containing a procedure/room charge."""
    if admission_days is not None and admission_days >= 1:
        return True
    return any(i.category == ItemCategory.PROCEDURE for i in items)


def check_unbundled_consumables(
    items: Sequence[ResolvedLineItem], admission_days: int | None, currency: str
) -> list[RuleFindingOut]:
    """Routine consumables billed on top of procedure/room charges.

    A standalone retail pharmacy bill (no stay, no procedure) is never flagged: buying gloves
    over the counter is legitimate.
    """
    if not has_clinical_context(items, admission_days):
        return []
    findings: list[RuleFindingOut] = []
    for item in items:
        if not item.is_bundled_item or item.line_total <= ZERO:
            continue
        findings.append(
            _finding(
                RuleCode.UNBUNDLED_CONSUMABLE,
                Severity.WARNING,
                item,
                billed=item.line_total,
                fair=ZERO,
                explanation=(
                    f"{line_label(item)} bills '{_canonical(item)}' separately for "
                    f"{fmt(item.line_total, currency)}. Routine clinical consumables are "
                    f"bundled into the procedure/room charges of this "
                    f"{'admission' if admission_days else 'procedure'} and should not be "
                    f"charged again."
                ),
                citation=BUNDLING_CITATION,
            )
        )
    return findings


# --------------------------------------------------------------------------------------
# 5. DUPLICATE_CHARGE
# --------------------------------------------------------------------------------------


def _normalised_description(raw: str | None) -> str:
    return " ".join((raw or "").strip().upper().split())


def check_duplicate_charges(
    items: Sequence[ResolvedLineItem], currency: str
) -> list[RuleFindingOut]:
    """Second and later occurrences of the same charge, in bill order.

    * Diagnostics, procedures and auto labour: one per bill, so any repeat of the same
      reference item is a duplicate, whatever the quantity or description.
    * Pharmacy, consumables and auto parts: legitimately dispensed in several batches
      (ER dose + discharge supply), so only an identical reference + quantity + unit price
      repeat is flagged.
    * Unmatched lines: identical normalised description + quantity + unit price.
    """
    findings: list[RuleFindingOut] = []
    seen: dict[tuple[object, ...], ResolvedLineItem] = {}
    for item in items:
        if item.quantity <= 0:
            continue
        key: tuple[object, ...] | None
        if item.matched_reference_id is not None:
            if item.category in STRICT_DUPLICATE_CATEGORIES:
                key = ("REF", item.matched_reference_id)
            elif item.category in DISPENSE_DUPLICATE_CATEGORIES:
                key = ("REF_QP", item.matched_reference_id, item.quantity, item.unit_price)
            else:
                key = None
        else:
            description = _normalised_description(item.raw_description)
            key = ("RAW", description, item.quantity, item.unit_price) if description else None
        if key is None:
            continue
        original = seen.get(key)
        if original is None:
            seen[key] = item
            continue
        if item.line_total <= ZERO:
            continue
        what = f"'{_canonical(item)}'" if item.reference is not None else "an identical charge"
        findings.append(
            _finding(
                RuleCode.DUPLICATE_CHARGE,
                Severity.CRITICAL,
                item,
                billed=item.line_total,
                fair=ZERO,
                explanation=(
                    f"{line_label(item)} repeats {what} already billed on line "
                    f"{original.line_number} (page {original.page_number}) "
                    f"'{original.raw_description}'. The repeat charge of "
                    f"{fmt(item.line_total, currency)} is a duplicate."
                ),
                citation=_reference_citation(item) or INVOICE_ARITHMETIC_CITATION,
            )
        )
    return findings


# --------------------------------------------------------------------------------------
# 6. DURATION_ANOMALY
# --------------------------------------------------------------------------------------


def check_duration_anomalies(
    items: Sequence[ResolvedLineItem], admission_days: int | None, currency: str
) -> list[RuleFindingOut]:
    total_days, allocations = allocate_excess_days(items, admission_days)
    if not allocations or admission_days is None:
        return []
    findings: list[RuleFindingOut] = []
    for alloc in allocations:
        item = alloc.item
        if alloc.delta <= ZERO:
            continue
        findings.append(
            _finding(
                RuleCode.DURATION_ANOMALY,
                Severity.CRITICAL,
                item,
                billed=item.line_total,
                fair=max(ZERO, item.line_total - alloc.delta),
                explanation=(
                    f"The bill charges {total_days.normalize():f} bed-day(s) across all "
                    f"per-day lines, but the admission lasted {admission_days} day(s). "
                    f"{alloc.excess_days.normalize():f} excess day(s) at "
                    f"{fmt(item.unit_price, currency)}/day are attributed to the "
                    f"highest-priced line, {line_label(item)}: "
                    f"{fmt(alloc.delta, currency)} overbilled."
                ),
                citation=DURATION_CITATION,
            )
        )
    return findings


# --------------------------------------------------------------------------------------
# 7. GRAND_TOTAL_MISMATCH
# --------------------------------------------------------------------------------------


def check_grand_total_mismatch(
    items: Sequence[ResolvedLineItem], stated_grand_total: Decimal | None, currency: str
) -> list[RuleFindingOut]:
    """A grand total padded above the sum of the line totals. Discounts are ignored."""
    if stated_grand_total is None or stated_grand_total <= ZERO:
        return []
    items_sum = money(sum((i.line_total for i in items), ZERO))
    if stated_grand_total <= items_sum + GRAND_TOTAL_TOLERANCE:
        return []
    return [
        _finding(
            RuleCode.GRAND_TOTAL_MISMATCH,
            Severity.CRITICAL,
            None,
            billed=stated_grand_total,
            fair=items_sum,
            explanation=(
                f"The stated grand total is {fmt(stated_grand_total, currency)}, but the "
                f"{len(items)} line total(s) add up to {fmt(items_sum, currency)}. The "
                f"bottom line is padded by {fmt(stated_grand_total - items_sum, currency)}."
            ),
            citation=GRAND_TOTAL_CITATION,
        )
    ]


def _canonical(item: ResolvedLineItem) -> str:
    return item.reference.canonical_name if item.reference is not None else item.raw_description
