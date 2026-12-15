"""Step 3 verification: the deterministic forensic rules and the no-double-counting engine.

Pure unit tests: no database, no models, no network. Every amount is an exact Decimal.
"""

from __future__ import annotations

import ast
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.forensics import (
    ForensicsEngine,
    check_arithmetic_mismatches,
    check_duplicate_charges,
    check_duration_anomalies,
    check_grand_total_mismatch,
    check_price_ceilings,
    check_tax_slabs,
    check_unbundled_consumables,
    run_forensic_audit,
)
from app.forensics.rules import applied_tax_rate, billing_convention
from app.models.forensics import RuleCode, Severity
from app.schemas.contracts import (
    ForensicAuditResult,
    LineAuditVerdict,
    ReferenceItemOut,
    ResolvedLineItem,
    RuleFindingOut,
)

D = Decimal
INR = "INR"
FORENSICS_DIR = Path(__file__).resolve().parents[1] / "app" / "forensics"


# --------------------------------------------------------------------------------------
# Builders
# --------------------------------------------------------------------------------------


def ref(
    sku: str,
    name: str,
    category: str,
    uom: str,
    ceiling: str,
    tax: str,
    *,
    bundled: bool = False,
    source: str = "NPPA_DPCO_2025",
) -> ReferenceItemOut:
    return ReferenceItemOut(
        id=uuid.uuid5(uuid.NAMESPACE_DNS, sku),
        sku_code=sku,
        canonical_name=name,
        category=category,
        unit_of_measure=uom,
        ceiling_price=ceiling,
        expected_tax_rate=tax,
        regulatory_source=source,
        is_bundled_item=bundled,
    )


AMOXCLAV = ref(
    "PH-AMOXCLAV-625-TAB", "Amoxicillin 500mg + Clavulanic Acid 125mg Tablet",
    "PHARMACY", "TAB", "20.40", "12.00",
)
PCM650 = ref("PH-PCM-650-TAB", "Paracetamol 650mg Tablet", "PHARMACY", "TAB", "2.04", "12.00")
INSULIN = ref(
    "PH-INSGLAR-100-CART", "Insulin Glargine 100IU/ml Cartridge", "PHARMACY", "UNIT",
    "590.00", "5.00",
)
CBC = ref(
    "DX-CBC", "Complete Blood Count (CBC)", "DIAGNOSTIC", "TEST", "150.00", "0.00",
    source="CGHS_RATE_2025",
)
GLOVES = ref(
    "CN-GLOVE-NITRILE-PR", "Sterile Nitrile Examination Gloves (Pair)", "CONSUMABLE", "UNIT",
    "18.00", "12.00", bundled=True, source="NPPA_MEDICAL_DEVICE_2025",
)
SYRINGE = ref(
    "CN-SYRINGE-5ML", "Disposable Syringe 5ml with Needle", "CONSUMABLE", "UNIT",
    "8.00", "12.00", bundled=True, source="NPPA_MEDICAL_DEVICE_2025",
)
STENT = ref(
    "CN-STENT-DES", "Drug Eluting Coronary Stent", "CONSUMABLE", "UNIT",
    "38933.00", "12.00", source="NPPA_MEDICAL_DEVICE_2025",
)
ICU = ref(
    "PR-ICU-DAY", "ICU Bed Charges per Day", "PROCEDURE", "DAY", "5400.00", "0.00",
    source="CGHS_RATE_2025",
)
WARD = ref(
    "PR-WARD-DAY", "General Ward Bed Charges per Day", "PROCEDURE", "DAY", "1500.00", "0.00",
    source="CGHS_RATE_2025",
)
PVT_ROOM = ref(
    "PR-PVTROOM-DAY", "Private Single Room Charges per Day", "PROCEDURE", "DAY", "6000.00",
    "5.00", source="CGHS_RATE_2025",
)
BRAKE_LABOR = ref(
    "AL-BRAKEPAD-FRT", "Front Brake Pad Set Replacement Labor", "AUTO_LABOR", "HOUR",
    "650.00", "18.00", source="OEM_STANDARD_RATE_2025",
)


def line(
    n: int,
    desc: str,
    qty: str,
    price: str,
    total: str,
    *,
    tax: str = "0.00",
    rate: str | None = None,
    reference: ReferenceItemOut | None = None,
    effective: str | None = None,
    page: int = 1,
) -> ResolvedLineItem:
    data: dict[str, Any] = {
        "line_number": n,
        "page_number": page,
        "raw_description": desc,
        "quantity": qty,
        "unit_price": price,
        "tax_amount": tax,
        "tax_rate_applied": rate,
        "line_total": total,
    }
    if reference is not None:
        data |= {
            "reference": reference,
            "match_method": "ALIAS",
            "match_confidence": "1",
            "unit_of_measure": reference.unit_of_measure.value,
            "effective_ceiling_price": effective,
        }
    else:
        data |= {"match_method": "UNMATCHED", "match_confidence": "0.1"}
    return ResolvedLineItem.model_validate(data)


def assert_conserved(result: ForensicAuditResult) -> None:
    assert result.total_verified_fair + result.total_overcharge == result.total_billed
    for v in result.line_verdicts:
        assert D("0.00") <= v.fair_line_total <= v.billed_line_total
        assert v.overcharge_delta == v.billed_line_total - v.fair_line_total
    for f in result.findings:
        assert f.overcharge_delta == f.billed_amount - f.fair_amount
        assert f.explanation.strip()


def only(findings: list[RuleFindingOut]) -> RuleFindingOut:
    assert len(findings) == 1, findings
    return findings[0]


engine = ForensicsEngine()


# ======================================================================================
# 1. PRICE_CEILING_EXCEEDED
# ======================================================================================


class TestPriceCeiling:
    def test_flags_overpriced_nppa_drug_with_exact_delta(self) -> None:
        item = line(1, "TAB AUGMENTIN 625", "10", "28.75", "287.50", reference=AMOXCLAV,
                    effective="20.40")
        f = only(check_price_ceilings([item], INR))
        assert f.rule_code is RuleCode.PRICE_CEILING_EXCEEDED
        assert f.severity is Severity.CRITICAL
        assert (f.billed_amount, f.fair_amount, f.overcharge_delta) == (
            D("287.50"), D("204.00"), D("83.50"),
        )
        assert f.citation is not None and "NPPA_DPCO_2025" in f.citation
        assert "INR 28.75" in f.explanation and "INR 20.40" in f.explanation
        assert (f.line_number, f.page_number) == (1, 1)

    def test_pack_scaled_effective_ceiling_is_used(self) -> None:
        # 2 strips of 1x10 at 250/strip vs. a strip ceiling of 204.00.
        item = line(1, "AUGMENTIN 625 DUO (1X10)", "2", "250.00", "500.00",
                    reference=AMOXCLAV, effective="204.00")
        f = only(check_price_ceilings([item], INR))
        assert f.overcharge_delta == D("92.00")
        result = engine.audit([item])
        assert result.line_verdicts[0].fair_line_total == D("408.00")
        assert result.total_overcharge == D("92.00")

    def test_falls_back_to_reference_ceiling(self) -> None:
        item = line(1, "DOLO 650", "15", "2.50", "37.50", reference=PCM650)
        assert item.effective_ceiling_price is None
        f = only(check_price_ceilings([item], INR))
        assert f.fair_amount == D("30.60")  # 15 x 2.04
        assert f.overcharge_delta == D("6.90")

    @pytest.mark.parametrize("price", ["20.40", "20.41"])
    def test_at_or_within_tolerance_not_flagged(self, price: str) -> None:
        item = line(1, "AUGMENTIN", "1", price, price, reference=AMOXCLAV, effective="20.40")
        assert check_price_ceilings([item], INR) == []

    def test_unmatched_lines_ignored(self) -> None:
        item = line(1, "MYSTERY TONIC", "1", "99999.00", "99999.00")
        assert check_price_ceilings([item], INR) == []


# ======================================================================================
# 2. ARITHMETIC_MISMATCH (+ tax-inclusive MRP exemption)
# ======================================================================================


class TestArithmetic:
    def test_flags_2_x_100_billed_as_250(self) -> None:
        item = line(1, "SYRINGE PUMP RENTAL", "2", "100.00", "250.00")
        f = only(check_arithmetic_mismatches([item], INR))
        assert f.rule_code is RuleCode.ARITHMETIC_MISMATCH
        assert f.severity is Severity.CRITICAL
        assert (f.billed_amount, f.fair_amount, f.overcharge_delta) == (
            D("250.00"), D("200.00"), D("50.00"),
        )

    def test_tax_inclusive_mrp_receipt_is_not_flagged(self) -> None:
        item = line(1, "TAB DOLO 650 (MRP incl. GST)", "2", "100.00", "200.00", tax="21.43")
        assert billing_convention(item) == "INCLUSIVE"
        assert check_arithmetic_mismatches([item], INR) == []
        assert applied_tax_rate(item) == D("12.00")  # 21.43 / (200 - 21.43)

    def test_correct_tax_exclusive_line_is_not_flagged(self) -> None:
        item = line(1, "LAB KIT", "2", "100.00", "218.00", tax="18.00")
        assert billing_convention(item) == "EXCLUSIVE"
        assert check_arithmetic_mismatches([item], INR) == []

    def test_padded_tax_exclusive_line_is_flagged_against_exclusive_total(self) -> None:
        item = line(1, "LAB KIT", "2", "100.00", "230.00", tax="18.00")
        f = only(check_arithmetic_mismatches([item], INR))
        assert f.fair_amount == D("218.00")
        assert f.overcharge_delta == D("12.00")
        assert "+ tax" in f.explanation

    @pytest.mark.parametrize("total", ["200.05", "199.95", "190.00"])
    def test_rounding_tolerance_and_undercharges_ignored(self, total: str) -> None:
        item = line(1, "ITEM", "2", "100.00", total)
        assert check_arithmetic_mismatches([item], INR) == []

    def test_fractional_quantities_round_half_up(self) -> None:
        # 1.5 x 33.33 = 49.995 -> 50.00 (HALF_UP); 50.00 is exact, 50.06 is not.
        assert check_arithmetic_mismatches([line(1, "X", "1.5", "33.33", "50.00")], INR) == []
        f = only(check_arithmetic_mismatches([line(1, "X", "1.5", "33.33", "50.06")], INR))
        assert f.fair_amount == D("50.00")
        assert f.overcharge_delta == D("0.06")

    def test_unmatched_line_fair_total_is_arithmetic_total(self) -> None:
        result = engine.audit([line(1, "SYRINGE PUMP RENTAL", "2", "100.00", "250.00")])
        verdict = result.line_verdicts[0]
        assert verdict.status == "CRITICAL"
        assert verdict.fair_line_total == D("200.00")
        assert verdict.overcharge_delta == D("50.00")


# ======================================================================================
# 3. TAX_SLAB_VIOLATION
# ======================================================================================


class TestTaxSlab:
    def test_18_percent_on_exempt_diagnostic(self) -> None:
        item = line(1, "CBC", "1", "150.00", "177.00", tax="27.00", rate="18", reference=CBC)
        f = only(check_tax_slabs([item], INR))
        assert f.rule_code is RuleCode.TAX_SLAB_VIOLATION
        assert f.severity is Severity.WARNING
        assert (f.billed_amount, f.fair_amount, f.overcharge_delta) == (
            D("27.00"), D("0.00"), D("27.00"),
        )
        assert "18.00%" in f.explanation and "0.00%" in f.explanation
        assert f.citation is not None and "CGHS_RATE_2025" in f.citation

        result = engine.audit([item])
        verdict = result.line_verdicts[0]
        assert verdict.status == "WARNING"
        assert verdict.fair_line_total == D("150.00")
        assert verdict.overcharge_delta == D("27.00")

    def test_18_percent_on_5_percent_insulin_rate_inferred(self) -> None:
        item = line(1, "LANTUS CARTRIDGE", "1", "590.00", "696.20", tax="106.20",
                    reference=INSULIN)
        assert item.tax_rate_applied is None
        f = only(check_tax_slabs([item], INR))
        assert f.billed_amount == D("106.20")
        assert f.fair_amount == D("29.50")  # 5% of 590.00
        assert f.overcharge_delta == D("76.70")
        assert engine.audit([item]).line_verdicts[0].fair_line_total == D("619.50")

    def test_rate_without_itemised_tax_is_computed(self) -> None:
        item = line(1, "CBC", "1", "150.00", "150.00", rate="18", reference=CBC)
        f = only(check_tax_slabs([item], INR))
        assert f.billed_amount == D("27.00")

    @pytest.mark.parametrize(("rate", "tax", "total"), [("5", "29.50", "619.50"),
                                                        ("5.40", "31.86", "621.86")])
    def test_correct_slab_or_within_half_point_not_flagged(
        self, rate: str, tax: str, total: str
    ) -> None:
        item = line(1, "LANTUS", "1", "590.00", total, tax=tax, rate=rate, reference=INSULIN)
        assert check_tax_slabs([item], INR) == []

    def test_unmatched_and_untaxed_lines_ignored(self) -> None:
        assert check_tax_slabs([line(1, "X", "1", "100", "118", tax="18", rate="18")], INR) == []
        assert check_tax_slabs([line(1, "CBC", "1", "150", "150", reference=CBC)], INR) == []


# ======================================================================================
# 4. UNBUNDLED_CONSUMABLE (context sensitive)
# ======================================================================================


class TestUnbundled:
    def test_flags_gloves_and_syringes_on_procedure_bill(self) -> None:
        items = [
            line(1, "ICU CHARGES", "1", "5400.00", "5400.00", reference=ICU),
            line(2, "NITRILE GLOVES", "4", "18.00", "72.00", reference=GLOVES),
            line(3, "SYRINGE 5ML", "6", "8.00", "48.00", reference=SYRINGE),
            line(4, "DES STENT", "1", "38933.00", "38933.00", reference=STENT),
        ]
        findings = check_unbundled_consumables(items, None, INR)
        assert [f.line_number for f in findings] == [2, 3]
        assert all(f.rule_code is RuleCode.UNBUNDLED_CONSUMABLE for f in findings)
        assert all(f.severity is Severity.WARNING for f in findings)
        assert [f.overcharge_delta for f in findings] == [D("72.00"), D("48.00")]
        assert all(f.fair_amount == D("0.00") for f in findings)

        result = engine.audit(items)
        assert result.total_overcharge == D("120.00")
        assert [v.status for v in result.line_verdicts] == [
            "VERIFIED", "WARNING", "WARNING", "VERIFIED",
        ]

    def test_admission_alone_establishes_context(self) -> None:
        items = [line(1, "NITRILE GLOVES", "2", "18.00", "36.00", reference=GLOVES)]
        assert len(check_unbundled_consumables(items, 2, INR)) == 1

    def test_standalone_retail_pharmacy_bill_not_flagged(self) -> None:
        items = [
            line(1, "DOLO 650", "15", "2.04", "30.60", reference=PCM650),
            line(2, "NITRILE GLOVES", "4", "18.00", "72.00", reference=GLOVES),
            line(3, "SYRINGE 5ML", "6", "8.00", "48.00", reference=SYRINGE),
        ]
        assert check_unbundled_consumables(items, None, INR) == []
        result = engine.audit(items)
        assert result.findings == []
        assert result.total_overcharge == D("0.00")
        assert {v.status for v in result.line_verdicts} == {"VERIFIED"}


# ======================================================================================
# 5. DUPLICATE_CHARGE
# ======================================================================================


class TestDuplicates:
    def test_same_diagnostic_under_two_descriptions(self) -> None:
        items = [
            line(1, "CBC", "1", "150.00", "150.00", reference=CBC),
            line(2, "COMPLETE HAEMOGRAM", "1", "150.00", "150.00", reference=CBC, page=2),
        ]
        f = only(check_duplicate_charges(items, INR))
        assert f.rule_code is RuleCode.DUPLICATE_CHARGE
        assert f.severity is Severity.CRITICAL
        assert (f.line_number, f.page_number) == (2, 2)
        assert f.overcharge_delta == D("150.00")
        assert "line 1" in f.explanation

    def test_strict_categories_flag_even_with_different_quantity(self) -> None:
        items = [
            line(1, "BRAKE PAD LABOUR", "1", "650.00", "650.00", reference=BRAKE_LABOR),
            line(2, "FRT BRK PAD R&R", "2", "650.00", "1300.00", reference=BRAKE_LABOR),
        ]
        assert only(check_duplicate_charges(items, INR)).line_number == 2

    def test_split_pharmacy_dispenses_are_allowed(self) -> None:
        items = [
            line(1, "DOLO 650 (ER)", "2", "2.04", "4.08", reference=PCM650),
            line(2, "DOLO 650 (DISCHARGE)", "10", "2.04", "20.40", reference=PCM650),
        ]
        assert check_duplicate_charges(items, INR) == []

    def test_identical_pharmacy_repeat_is_flagged(self) -> None:
        items = [
            line(1, "DOLO 650", "10", "2.04", "20.40", reference=PCM650),
            line(2, "DOLO 650", "10", "2.04", "20.40", reference=PCM650),
            line(3, "DOLO 650", "10.000", "2.040", "20.40", reference=PCM650),
        ]
        findings = check_duplicate_charges(items, INR)
        assert [f.line_number for f in findings] == [2, 3]

    def test_unmatched_duplicates_use_normalised_description(self) -> None:
        items = [
            line(1, "Nebulisation  charges", "1", "300.00", "300.00"),
            line(2, " NEBULISATION CHARGES ", "1", "300.00", "300.00"),
            line(3, "NEBULISATION CHARGES", "2", "300.00", "600.00"),
        ]
        assert only(check_duplicate_charges(items, INR)).line_number == 2

    def test_duplicate_zeroes_line_in_engine(self) -> None:
        items = [
            line(1, "CBC", "1", "150.00", "150.00", reference=CBC),
            line(2, "HEMOGRAM", "1", "150.00", "150.00", reference=CBC),
        ]
        result = engine.audit(items)
        assert [v.fair_line_total for v in result.line_verdicts] == [D("150.00"), D("0.00")]
        assert result.total_overcharge == D("150.00")


# ======================================================================================
# 6. DURATION_ANOMALY
# ======================================================================================


class TestDuration:
    def test_five_room_days_on_three_day_admission(self) -> None:
        items = [
            line(1, "ICU CHARGES", "3", "5400.00", "16200.00", reference=ICU),
            line(2, "WARD CHARGES", "2", "1500.00", "3000.00", reference=WARD),
        ]
        f = only(check_duration_anomalies(items, 3, INR))
        assert f.rule_code is RuleCode.DURATION_ANOMALY
        assert f.severity is Severity.CRITICAL
        assert f.line_number == 1  # highest-priced DAY line takes the excess
        assert (f.billed_amount, f.fair_amount, f.overcharge_delta) == (
            D("16200.00"), D("5400.00"), D("10800.00"),
        )
        assert "5 bed-day" in f.explanation and "3 day" in f.explanation

        result = engine.audit(items, admission_days=3)
        assert result.line_verdicts[0].fair_line_total == D("5400.00")
        assert result.line_verdicts[1].status == "VERIFIED"
        assert result.total_overcharge == D("10800.00")

    def test_excess_spills_to_next_line_when_priciest_is_too_short(self) -> None:
        items = [
            line(1, "ICU", "1", "5400.00", "5400.00", reference=ICU),
            line(2, "WARD", "4", "1500.00", "6000.00", reference=WARD),
        ]
        findings = check_duration_anomalies(items, 2, INR)
        assert [(f.line_number, f.overcharge_delta) for f in findings] == [
            (1, D("5400.00")), (2, D("3000.00")),
        ]
        result = engine.audit(items, admission_days=2)
        assert result.total_overcharge == D("8400.00")
        assert result.total_verified_fair == D("3000.00")

    @pytest.mark.parametrize("admission_days", [None, 5, 6])
    def test_not_flagged_without_admission_or_within_stay(self, admission_days: int | None) -> None:
        items = [
            line(1, "ICU", "3", "5400.00", "16200.00", reference=ICU),
            line(2, "PVT ROOM", "2", "6000.00", "12000.00", reference=PVT_ROOM),
        ]
        assert check_duration_anomalies(items, admission_days, INR) == []


# ======================================================================================
# 7. GRAND_TOTAL_MISMATCH
# ======================================================================================


class TestGrandTotal:
    ITEMS = (
        line(1, "CONSULTATION", "1", "700.00", "700.00"),
        line(2, "DRESSING", "1", "300.00", "300.00"),
    )

    def test_padded_by_500(self) -> None:
        f = only(check_grand_total_mismatch(list(self.ITEMS), D("1500.00"), INR))
        assert f.rule_code is RuleCode.GRAND_TOTAL_MISMATCH
        assert f.line_number is None and f.page_number is None and f.line_item_id is None
        assert (f.billed_amount, f.fair_amount, f.overcharge_delta) == (
            D("1500.00"), D("1000.00"), D("500.00"),
        )
        result = engine.audit(list(self.ITEMS), stated_grand_total=D("1500.00"))
        assert result.total_billed == D("1500.00")
        assert result.total_verified_fair == D("1000.00")
        assert result.total_overcharge == D("500.00")
        assert all(v.status == "UNMATCHED" for v in result.line_verdicts)

    @pytest.mark.parametrize("stated", ["900.00", "1000.00", "1001.00", "0.00", None])
    def test_discounts_tolerance_and_missing_totals_ignored(self, stated: str | None) -> None:
        total = D(stated) if stated is not None else None
        assert check_grand_total_mismatch(list(self.ITEMS), total, INR) == []

    def test_just_above_tolerance_is_flagged(self) -> None:
        f = only(check_grand_total_mismatch(list(self.ITEMS), D("1001.01"), INR))
        assert f.overcharge_delta == D("1.01")


# ======================================================================================
# 8. No double counting
# ======================================================================================


class TestNoDoubleCounting:
    def test_ceiling_tax_and_arithmetic_on_one_line(self) -> None:
        # 10 tabs at 30.00 (ceiling 20.40), GST 18% (slab 12%), totalled 400 instead of 354.
        item = line(1, "TAB AUGMENTIN 625", "10", "30.00", "400.00", tax="54.00", rate="18",
                    reference=AMOXCLAV, effective="20.40")
        result = engine.audit([item])
        codes = {f.rule_code for f in result.findings}
        assert codes == {
            RuleCode.PRICE_CEILING_EXCEEDED,
            RuleCode.TAX_SLAB_VIOLATION,
            RuleCode.ARITHMETIC_MISMATCH,
        }
        naive_sum = sum((f.overcharge_delta for f in result.findings), D("0"))
        assert naive_sum == D("160.00")  # 96 + 18 + 46: overlapping, never used

        verdict = only_verdict(result)
        # Fair = 10 x 20.40 = 204.00, plus 12% GST 24.48 = 228.48.
        assert verdict.fair_line_total == D("228.48")
        assert verdict.overcharge_delta == D("171.52")
        assert verdict.status == "CRITICAL"
        assert verdict.rule_codes == [
            "ARITHMETIC_MISMATCH", "PRICE_CEILING_EXCEEDED", "TAX_SLAB_VIOLATION",
        ]
        assert result.total_billed == D("400.00")
        assert result.total_verified_fair + result.total_overcharge == result.total_billed
        assert_conserved(result)

    def test_duplicate_that_is_also_overpriced_counts_once(self) -> None:
        items = [
            line(1, "CBC", "1", "400.00", "400.00", reference=CBC),
            line(2, "HEMOGRAM", "1", "400.00", "400.00", reference=CBC),
        ]
        result = engine.audit(items)
        dup_line = result.line_verdicts[1]
        assert set(dup_line.rule_codes) == {"PRICE_CEILING_EXCEEDED", "DUPLICATE_CHARGE"}
        assert dup_line.overcharge_delta == D("400.00")  # not 400 + 250
        assert result.total_overcharge == D("650.00")  # 250 (line 1) + 400 (line 2)
        assert_conserved(result)

    def test_overpriced_room_beyond_stay_counts_once(self) -> None:
        # 5 private-room days at 7000 (ceiling 6000) on a 3-day stay.
        item = line(1, "PVT ROOM", "5", "7000.00", "35000.00", reference=PVT_ROOM)
        result = engine.audit([item], admission_days=3)
        assert {f.rule_code for f in result.findings} == {
            RuleCode.PRICE_CEILING_EXCEEDED, RuleCode.DURATION_ANOMALY,
        }
        # Fair = 3 days x 6000 = 18000, so overcharge 17000 (not 5000 + 14000 = 19000).
        assert only_verdict(result).fair_line_total == D("18000.00")
        assert result.total_overcharge == D("17000.00")
        assert_conserved(result)

    def test_padded_grand_total_with_line_findings(self) -> None:
        items = [
            line(1, "TAB AUGMENTIN 625", "10", "30.00", "300.00", reference=AMOXCLAV),
            line(2, "CBC", "1", "150.00", "150.00", reference=CBC),
        ]
        result = engine.audit(items, stated_grand_total=D("950.00"))
        assert result.total_billed == D("950.00")
        assert result.total_verified_fair == D("354.00")
        assert result.total_overcharge == D("596.00")  # 96 ceiling + 500 padding
        assert_conserved(result)


def only_verdict(result: ForensicAuditResult) -> LineAuditVerdict:
    assert len(result.line_verdicts) == 1
    return result.line_verdicts[0]


# ======================================================================================
# 9. End-to-end hospital bill, statuses, determinism and guards
# ======================================================================================


def _hospital_bill() -> list[ResolvedLineItem]:
    return [
        line(1, "ICU CHARGES", "3", "5400.00", "16200.00", reference=ICU),
        line(2, "WARD CHARGES", "2", "1500.00", "3000.00", reference=WARD),
        line(3, "TAB AUGMENTIN 625 (1X10)", "2", "250.00", "560.00", tax="60.00", rate="12",
             reference=AMOXCLAV, effective="204.00"),
        line(4, "CBC", "1", "150.00", "177.00", tax="27.00", rate="18", reference=CBC),
        line(5, "HEMOGRAM", "1", "150.00", "150.00", reference=CBC),
        line(6, "NITRILE GLOVES", "10", "18.00", "180.00", reference=GLOVES),
        line(7, "DOLO 650", "15", "2.04", "30.60", reference=PCM650),
        line(8, "DIET CHARGES", "3", "250.00", "750.00"),
    ]


class TestEngineEndToEnd:
    def test_full_hospital_bill(self) -> None:
        result = run_forensic_audit(
            _hospital_bill(), stated_grand_total=D("21547.60"), admission_days=3
        )
        assert_conserved(result)
        statuses = {v.line_number: v.status for v in result.line_verdicts}
        assert statuses == {
            1: "CRITICAL",  # duration (2 excess days at the ICU rate)
            2: "VERIFIED",
            3: "CRITICAL",  # price ceiling
            4: "WARNING",  # tax slab
            5: "CRITICAL",  # duplicate CBC
            6: "WARNING",  # unbundled gloves
            7: "VERIFIED",
            8: "UNMATCHED",
        }
        fair = {v.line_number: v.fair_line_total for v in result.line_verdicts}
        assert fair == {
            1: D("5400.00"), 2: D("3000.00"), 3: D("456.96"), 4: D("150.00"),
            5: D("0.00"), 6: D("0.00"), 7: D("30.60"), 8: D("750.00"),
        }
        lines_sum = sum((v.billed_line_total for v in result.line_verdicts), D("0"))
        assert lines_sum == D("21047.60")
        assert result.total_billed == D("21547.60")  # + 500.00 grand-total padding
        assert result.total_verified_fair == D("9787.56")
        assert result.total_overcharge == D("11760.04")

    def test_deterministic(self) -> None:
        a = run_forensic_audit(_hospital_bill(), D("21547.60"), 3)
        b = run_forensic_audit(_hospital_bill(), D("21547.60"), 3)
        assert a.model_dump() == b.model_dump()

    def test_clean_bill_is_fully_verified(self) -> None:
        items = [
            line(1, "DOLO 650", "15", "2.04", "30.60", reference=PCM650),
            line(2, "CBC", "1", "150.00", "150.00", reference=CBC),
        ]
        result = engine.audit(items, stated_grand_total=D("180.60"))
        assert result.findings == []
        assert result.total_overcharge == D("0.00")
        assert result.total_verified_fair == result.total_billed == D("180.60")

    def test_exclusive_line_keeps_its_own_tax_rounding(self) -> None:
        # Tax computed per unit by the biller (3 x 0.245 = 0.74, not 0.73): no finding,
        # so the line is fair at exactly what was billed.
        item = line(1, "DOLO 650", "3", "2.04", "6.86", tax="0.74", rate="12", reference=PCM650)
        result = engine.audit([item])
        assert result.findings == []
        assert only_verdict(result).fair_line_total == D("6.86")

    def test_money_is_never_float(self) -> None:
        result = run_forensic_audit(_hospital_bill(), D("21547.60"), 3)

        def walk(value: object) -> None:
            assert not isinstance(value, float), value
            if isinstance(value, dict):
                for v in value.values():
                    walk(v)
            elif isinstance(value, list):
                for v in value:
                    walk(v)

        walk(result.model_dump())

    def test_forensics_source_has_no_float_and_no_llm(self) -> None:
        for path in FORENSICS_DIR.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    assert node.id != "float", f"float used in {path.name}"
                if isinstance(node, ast.Constant):
                    assert not isinstance(node.value, float), f"float literal in {path.name}"
                if isinstance(node, ast.Import | ast.ImportFrom):
                    names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                    assert not any(
                        n.split(".")[0] in {"openai", "anthropic", "fastembed", "httpx"}
                        for n in names
                    ), f"forbidden import in {path.name}"

    def test_matched_line_without_reference_data_is_rejected(self) -> None:
        item = ResolvedLineItem.model_validate(
            {"line_number": 1, "raw_description": "X", "quantity": "1", "unit_price": "1",
             "line_total": "1", "matched_reference_id": uuid.uuid4(), "match_method": "ALIAS"}
        )
        with pytest.raises(ValueError, match="reference data is not loaded"):
            engine.audit([item])

    def test_duplicate_line_positions_rejected(self) -> None:
        with pytest.raises(ValueError, match="duplicate line position"):
            engine.audit([line(1, "A", "1", "1", "1"), line(1, "B", "1", "1", "1")])

    def test_empty_bill(self) -> None:
        result = engine.audit([], stated_grand_total=D("100.00"))
        assert result.total_billed == D("100.00")
        assert result.total_verified_fair == D("0.00")
        assert result.total_overcharge == D("100.00")


# ======================================================================================
# 10. Contract guards
# ======================================================================================


class TestContracts:
    def test_verdict_identity_enforced(self) -> None:
        with pytest.raises(ValidationError):
            LineAuditVerdict(line_number=1, status="CRITICAL", billed_line_total="100",
                             fair_line_total="60", overcharge_delta="30")
        with pytest.raises(ValidationError):
            LineAuditVerdict(line_number=1, status="VERIFIED", billed_line_total="100",
                             fair_line_total="120", overcharge_delta="0")
        with pytest.raises(ValidationError):
            LineAuditVerdict(line_number=1, status="FINE", billed_line_total="1",
                             fair_line_total="1", overcharge_delta="0")

    def test_result_conservation_enforced(self) -> None:
        with pytest.raises(ValidationError, match="total_billed"):
            ForensicAuditResult(total_billed="100", total_verified_fair="60",
                                total_overcharge="30", findings=[], line_verdicts=[])

    def test_step1_rule_codes_still_accepted(self) -> None:
        finding = RuleFindingOut(
            rule_code="PRICE_ABOVE_CEILING", severity="CRITICAL", billed_amount="10",
            fair_amount="5", overcharge_delta="5", explanation="legacy",
        )
        assert finding.line_number is None
