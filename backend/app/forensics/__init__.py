"""Deterministic forensic rule engine. Pure Python + Decimal: no LLMs, no floats, no I/O."""

from app.forensics.engine import ForensicsEngine, run_forensic_audit
from app.forensics.rules import (
    check_arithmetic_mismatches,
    check_duplicate_charges,
    check_duration_anomalies,
    check_grand_total_mismatch,
    check_price_ceilings,
    check_tax_slabs,
    check_unbundled_consumables,
)

__all__ = [
    "ForensicsEngine",
    "check_arithmetic_mismatches",
    "check_duplicate_charges",
    "check_duration_anomalies",
    "check_grand_total_mismatch",
    "check_price_ceilings",
    "check_tax_slabs",
    "check_unbundled_consumables",
    "run_forensic_audit",
]
