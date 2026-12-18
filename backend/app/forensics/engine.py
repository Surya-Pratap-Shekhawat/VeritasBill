"""Forensics engine: runs every rule, then rolls findings up without double counting.

Findings explain *why* a line is wrong. Several can hit the same money: an overpriced,
over-taxed, mis-added line has three findings, and their deltas overlap. So the engine never
adds finding deltas together. For each line it recomputes one canonical `fair_line_total`
from first principles (fair quantity x fair unit price + fair tax), and the line's
overcharge is `line_total - fair_line_total`.

Invariants (checked by `ForensicAuditResult` on construction):
* 0 <= fair_line_total <= billed_line_total for every line.
* A line with no finding is fair at its billed total: every unit of overcharge is backed
  by at least one citable finding.
* total_verified_fair + total_overcharge == total_billed, to the paisa.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from app.forensics.rules import (
    HUNDRED,
    ZERO,
    allocate_excess_days,
    applied_tax_rate,
    billing_convention,
    ceiling_for,
    check_arithmetic_mismatches,
    check_duplicate_charges,
    check_duration_anomalies,
    check_grand_total_mismatch,
    check_price_ceilings,
    check_tax_slabs,
    check_unbundled_consumables,
    line_key,
    money,
    statutory_tax_rate,
)
from app.models.forensics import RuleCode, Severity
from app.schemas.contracts import (
    ForensicAuditResult,
    LineAuditVerdict,
    ResolvedLineItem,
    RuleFindingOut,
)

ZEROING_RULES: frozenset[RuleCode] = frozenset(
    {RuleCode.DUPLICATE_CHARGE, RuleCode.UNBUNDLED_CONSUMABLE}
)


class ForensicsEngine:
    """Stateless and deterministic. One instance can be shared freely."""

    def audit(
        self,
        items: Sequence[ResolvedLineItem],
        stated_grand_total: Decimal | None = None,
        admission_days: int | None = None,
        currency: str = "INR",
        *,
        invoice_date: date | None = None,
    ) -> ForensicAuditResult:
        """Audit a bill. `invoice_date` selects the GST slabs in force on that date."""
        items = list(items)
        self._validate(items)

        findings: list[RuleFindingOut] = [
            *check_arithmetic_mismatches(items, currency),
            *check_price_ceilings(items, currency),
            *check_tax_slabs(items, currency, invoice_date),
            *check_unbundled_consumables(items, admission_days, currency),
            *check_duplicate_charges(items, currency),
            *check_duration_anomalies(items, admission_days, currency),
            *check_grand_total_mismatch(items, stated_grand_total, currency),
        ]

        by_line: dict[tuple[int, int], list[RuleFindingOut]] = defaultdict(list)
        for finding in findings:
            if finding.line_number is not None:
                by_line[(finding.page_number or 1, finding.line_number)].append(finding)

        _, allocations = allocate_excess_days(items, admission_days)
        excess_days = {line_key(a.item): a.excess_days for a in allocations}

        verdicts = [
            self._verdict(item, by_line.get(line_key(item), []), excess_days, invoice_date)
            for item in items
        ]

        line_items_billed = sum((v.billed_line_total for v in verdicts), ZERO)
        grand_total_padding = sum(
            (f.overcharge_delta for f in findings if f.rule_code == RuleCode.GRAND_TOTAL_MISMATCH),
            ZERO,
        )
        total_billed = money(line_items_billed + grand_total_padding)
        total_verified_fair = money(sum((v.fair_line_total for v in verdicts), ZERO))
        total_overcharge = money(total_billed - total_verified_fair)

        return ForensicAuditResult(
            total_billed=total_billed,
            total_verified_fair=total_verified_fair,
            total_overcharge=total_overcharge,
            findings=findings,
            line_verdicts=verdicts,
        )

    # ---------------------------------------------------------------- validation

    @staticmethod
    def _validate(items: list[ResolvedLineItem]) -> None:
        seen: set[tuple[int, int]] = set()
        for item in items:
            key = line_key(item)
            if key in seen:
                raise ValueError(f"duplicate line position page {key[0]} line {key[1]}")
            seen.add(key)
            if item.matched_reference_id is not None and item.reference is None:
                # Never mark a line VERIFIED without its catalogue data. Load it first
                # (e.g. selectinload(ExtractedLineItem.matched_reference)).
                raise ValueError(
                    f"line {item.line_number} (page {item.page_number}) is matched to "
                    f"{item.matched_reference_id} but its reference data is not loaded"
                )

    # ---------------------------------------------------------------- per-line rollup

    def _verdict(
        self,
        item: ResolvedLineItem,
        line_findings: list[RuleFindingOut],
        excess_days: dict[tuple[int, int], Decimal],
        invoice_date: date | None = None,
    ) -> LineAuditVerdict:
        codes = {f.rule_code for f in line_findings}
        fair = self._fair_line_total(item, codes, line_findings, excess_days, invoice_date)
        severities = {f.severity for f in line_findings}
        if Severity.CRITICAL in severities:
            status = "CRITICAL"
        elif Severity.WARNING in severities:
            status = "WARNING"
        elif item.matched_reference_id is not None:
            status = "VERIFIED"
        else:
            status = "UNMATCHED"
        return LineAuditVerdict(
            line_number=item.line_number,
            page_number=item.page_number,
            status=status,
            billed_line_total=item.line_total,
            fair_line_total=fair,
            overcharge_delta=max(ZERO, money(item.line_total - fair)),
            rule_codes=[code.value for code in dict.fromkeys(f.rule_code for f in line_findings)],
        )

    def _fair_line_total(
        self,
        item: ResolvedLineItem,
        codes: set[RuleCode],
        line_findings: list[RuleFindingOut],
        excess_days: dict[tuple[int, int], Decimal],
        invoice_date: date | None = None,
    ) -> Decimal:
        if not line_findings:
            return item.line_total
        if codes & ZEROING_RULES:
            return ZERO
        if item.matched_reference_id is None:
            arithmetic = [
                f.fair_amount for f in line_findings if f.rule_code == RuleCode.ARITHMETIC_MISMATCH
            ]
            return self._clamp(min([item.line_total, *arithmetic]), item.line_total)
        return self._clamp(
            self._recompute_matched(item, codes, excess_days, invoice_date), item.line_total
        )

    @staticmethod
    def _recompute_matched(
        item: ResolvedLineItem,
        codes: set[RuleCode],
        excess_days: dict[tuple[int, int], Decimal],
        invoice_date: date | None = None,
    ) -> Decimal:
        """fair quantity x fair unit price, plus tax at the lower of applied and statutory rate."""
        ceiling = ceiling_for(item)
        fair_unit = min(item.unit_price, ceiling) if ceiling is not None else item.unit_price
        fair_qty = max(Decimal("0"), item.quantity - excess_days.get(line_key(item), Decimal("0")))
        fair_gross = money(fair_qty * fair_unit)

        applied = applied_tax_rate(item)
        expected = statutory_tax_rate(item, invoice_date)
        if applied is None:
            return fair_gross
        fair_rate = min(applied, expected) if expected is not None else applied
        base_changed = fair_unit != item.unit_price or fair_qty != item.quantity
        tax_changed = RuleCode.TAX_SLAB_VIOLATION in codes

        if billing_convention(item) == "EXCLUSIVE":
            if not (base_changed or tax_changed):
                return fair_gross + item.tax_amount  # keep the bill's own tax rounding
            return fair_gross + money(fair_gross * fair_rate / HUNDRED)

        # Tax-inclusive (MRP) or untaxed-but-rated line: the price already contains tax at
        # `applied`. Strip it, then re-apply the fair rate.
        if not tax_changed:
            return fair_gross
        pre_tax = fair_gross * HUNDRED / (HUNDRED + applied)
        return money(pre_tax * (HUNDRED + fair_rate) / HUNDRED)

    @staticmethod
    def _clamp(value: Decimal, line_total: Decimal) -> Decimal:
        return money(min(line_total, max(ZERO, value)))


def run_forensic_audit(
    items: Sequence[ResolvedLineItem],
    stated_grand_total: Decimal | None = None,
    admission_days: int | None = None,
    currency: str = "INR",
    *,
    invoice_date: date | None = None,
) -> ForensicAuditResult:
    """Convenience wrapper around `ForensicsEngine().audit`."""
    return ForensicsEngine().audit(
        items, stated_grand_total, admission_days, currency, invoice_date=invoice_date
    )
