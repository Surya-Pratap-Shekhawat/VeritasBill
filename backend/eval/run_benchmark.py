"""End-to-end benchmark: 30 synthetic bills with exact ground truth through the real pipeline.

Run from `backend/` (PostgreSQL seeded, see CLAUDE.md):

    python -m eval.run_benchmark                 # extractor follows ANTHROPIC_API_KEY
    python -m eval.run_benchmark --extractor deterministic
    python -m eval.run_benchmark --docs-dir eval/docs   # keep the generated documents

Each document goes through the same chain as the worker:
`extract_document_blocks` -> `extract_structured_bill` -> `EntityResolver` -> `ForensicsEngine`.

Corpus (seeded, reproducible): 30 bills in 6 categories. About 40% of the lines whose name
is not fixed by the scenario use free-form shorthand (`NOISY_NAMES`) that is in no catalogue
name or alias, so entity resolution is measured on the hybrid RRF tier too.
    clean                 5  compliant bills, including traps (retail gloves, non-repeat refills)
    price_ceiling         6  NPPA/CGHS/OEM ceiling breaches, pack-scaled strips, one arithmetic
    disguised_duplicate   5  repeats billed under an alias (and one legitimate re-dispense)
    unbundled_consumable  5  routine consumables during a stay (implants are not flagged)
    tax_and_duration      5  GST above the statutory slab, bed-days beyond the admission
    rotated_scan          4  5 degree, 150 DPI JPEG scans (OCR path), incl. a padded total

Metrics
    Line-item extraction P/R/F1: an extracted line counts when quantity and line total match
        the ground truth exactly and the description matches (normalised, ratio >= 0.85).
    Entity resolution top-1 accuracy: over aligned lines, resolved SKU == expected SKU
        (expected "no match" lines must abstain).
    Rule detection P/R/F1: findings keyed (rule code, ground-truth line | document level).
    Latency p50/p95: wall time per document for the whole chain, after a warm-up.

No floats: latencies are integer nanoseconds and every ratio is a `Decimal`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Final, Literal

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.data.reference_catalog import REFERENCE_CATALOG, CatalogEntry
from app.forensics.engine import ForensicsEngine
from app.models.forensics import RuleCode
from app.schemas.contracts import ResolvedLineItem
from app.services.embeddings import get_embedding_service
from app.services.entity_resolver import EntityResolver
from app.services.llm_extractor import describe_mode, extract_structured_bill
from app.services.ocr_pipeline import extract_document_blocks, get_ocr_engine
from app.services.sample_generator import (
    BillLine,
    BillSpec,
    money,
    render_bill_pdf,
    render_scanned_jpeg,
)

SEED: Final = 20261215
REPORT_PATH: Final = Path(__file__).resolve().parent / "benchmark_report.json"
DESCRIPTION_MATCH_RATIO: Final = Decimal("0.85")
RATIO_QUANTUM: Final = Decimal("0.0001")
NS_PER_MS: Final = 1_000_000

CATEGORIES: Final = (
    "clean",
    "price_ceiling",
    "disguised_duplicate",
    "unbundled_consumable",
    "tax_and_duration",
    "rotated_scan",
)

CATALOGUE: Final[dict[str, CatalogEntry]] = {entry.sku_code: entry for entry in REFERENCE_CATALOG}

P = RuleCode.PRICE_CEILING_EXCEEDED
T = RuleCode.TAX_SLAB_VIOLATION
U = RuleCode.UNBUNDLED_CONSUMABLE
DUP = RuleCode.DUPLICATE_CHARGE
DUR = RuleCode.DURATION_ANOMALY
A = RuleCode.ARITHMETIC_MISMATCH
G = RuleCode.GRAND_TOTAL_MISMATCH

Domain = Literal["hospital", "pharmacy", "diagnostic", "auto"]

VENDORS: Final[dict[str, tuple[str, ...]]] = {
    "hospital": (
        "KESTREL CARE MULTISPECIALITY HOSPITAL",
        "BLUE HERON GENERAL HOSPITAL",
        "SILVERPINE MEDICAL CENTRE",
        "MAPLEFORD HEART & LUNG INSTITUTE",
        "TERRACE VIEW NURSING HOME",
    ),
    "pharmacy": (
        "GREENLEAF CHEMISTS & DRUGGISTS",
        "WELLSPRING PHARMACY",
        "CORNERSTONE MEDICALS",
    ),
    "diagnostic": (
        "NORTHWIND DIAGNOSTICS & DAY SURGERY CENTRE",
        "CLEARVIEW IMAGING & PATHOLOGY",
        "QUARTZ LABS DIAGNOSTIC CENTRE",
    ),
    "auto": (
        "IRONLEAF MOTORS AUTHORISED SERVICE CENTRE",
        "REDLINE AUTOWORKS",
        "COPPERGATE CAR CARE",
    ),
}
# Free-form shorthand as it appears on real bills. None of these strings is a catalogue
# name or alias, so they cannot hit the exact tier: they exercise the hybrid RRF resolver.
NOISY_NAMES: Final[dict[str, tuple[str, ...]]] = {
    "PH-PANTO-40-INJ": ("INJ PANTOP 40 IV", "Pantoprazole Inj 40 mg"),
    "PH-PANTO-40-TAB": ("TAB PANTOPRAZOLE 40", "Pantoprazole 40 Tab"),
    "PH-AMOXCLAV-625-TAB": ("AMOXY-CLAV 625 TAB", "Amoxicillin Clav 625mg"),
    "PH-PCM-650-TAB": ("TAB PARACETAMOL 650", "PCM 650mg Tab"),
    "PH-CEFTRI-1G-INJ": ("INJ CEFTRIAXONE 1GM", "Ceftriaxone Inj 1 gm"),
    "PH-NS-500-IVF": ("NS 0.9% 500 ML IV", "Sodium Chloride IV 500ml"),
    "PH-ONDAN-4-INJ": ("INJ ONDANSETRON 4MG", "Ondansetron Inj 4 mg"),
    "PH-ENOXA-40-PFS": ("INJ ENOXAPARIN 40MG PFS",),
    "PH-CETIRI-10-TAB": ("TAB CETIRIZINE 10MG",),
    "PH-INSGLAR-100-CART": ("Glargine Insulin 100 IU Cartridge",),
    "PH-METF-500-TAB": ("TAB METFORMIN 500",),
    "PH-AMLO-5-TAB": ("TAB AMLODIPINE 5MG",),
    "PH-ATOR-10-TAB": ("TAB ATORVASTATIN 10",),
    "PH-TELMI-40-TAB": ("TAB TELMISARTAN 40MG",),
    "PH-AZITH-500-TAB": ("TAB AZITHROMYCIN 500",),
    "PH-OMEP-20-CAP": ("CAP OMEPRAZOLE 20MG",),
    "PH-DICLO-75-INJ": ("INJ DICLOFENAC 75MG",),
    "PH-METRO-500-IVF": ("METRONIDAZOLE IV 100 ML",),
    "PH-RL-500-IVF": ("RL 500 ML IV FLUID",),
    "PH-TRAMA-50-INJ": ("INJ TRAMADOL 50MG",),
    "PH-MONTLEVO-10-TAB": ("TAB MONTELUKAST LEVOCETIRIZINE",),
    "DX-CBC": ("CBC BLOOD TEST", "Haemogram CBC"),
    "DX-LFT": ("LFT Liver Panel", "Liver Fn Test"),
    "DX-KFT": ("Renal Profile KFT",),
    "DX-LIPID": ("Lipid Test Fasting",),
    "DX-HBA1C": ("Glycosylated Hb HbA1c",),
    "DX-THYROID": ("T3 T4 TSH Profile",),
    "DX-MRI-BRAIN": ("MRI BRAIN W/O CONTRAST",),
    "DX-CT-CHEST": ("CT Chest Plain Study",),
    "DX-USG-ABD": ("Ultrasonography Abdomen",),
    "DX-ECHO-2D": ("Echocardiogram 2D",),
    "DX-CXR-PA": ("Chest Xray PA",),
    "DX-URINE-RM": ("Urine Routine Exam",),
    "DX-ECG-12": ("ECG 12 Lead Recording",),
    "DX-ELECTROLYTES": ("Electrolytes Na K Cl",),
    "PR-WARD-DAY": ("Ward Room Rent per day", "General Ward Room Rent"),
    "PR-ICU-DAY": ("ICU Room Charges", "MICU Bed per day"),
    "PR-PVTROOM-DAY": ("Private Room Rent per day",),
    "PR-CONSULT-SPEC": ("Consultation Specialist", "Specialist Visit"),
    "PR-ER-TRIAGE": ("Emergency Triage Charges",),
    "CN-GLOVE-NITRILE-PR": ("Gloves Nitrile Sterile", "Examination Gloves"),
    "CN-SYRINGE-5ML": ("Syringe 5 ml Disposable",),
    "CN-CANNULA-20G": ("Cannula 20 G IV",),
    "CN-GAUZE-STERILE": ("Sterile Gauze Pack",),
    "CN-ALCOHOL-SWAB": ("Alcohol Swab",),
    "CN-ECG-ELECTRODE": ("ECG Electrode Set",),
    "CN-MASK-3PLY": ("Face Mask 3 Ply",),
    "CN-IV-SET": ("IV Administration Set",),
    "CN-STENT-DES": ("Coronary Stent Drug Eluting",),
    "CN-BONEPLATE-TI": ("Titanium Plate Ortho",),
    "AL-OILSERVICE": ("Oil Change Labour",),
    "AL-AC-RECHARGE": ("AC Refrigerant Refill",),
    "AL-BRAKEPAD-FRT": ("Brake Pad Fitting Labour Front",),
    "AL-CLUTCH-RR": ("Clutch Replacement Labour",),
    "AL-ALIGN-BAL": ("Wheel Align + Balance",),
    "AP-OIL-5W30-1L": ("Engine Oil 5W30 Synthetic 1 Ltr",),
    "AP-OILFILTER": ("Filter Oil Element",),
    "AP-AIRFILTER": ("Air Cleaner Filter",),
    "AP-WIPER-PAIR": ("Wiper Blades Pair",),
    "AP-CABINFILTER": ("Cabin AC Filter",),
    "AP-BRAKEPAD-FRT": ("Brake Pad Kit Front OEM",),
    "AP-BATTERY-35AH": ("Battery 12V 35 Ah",),
}
NOISE_RATE: Final = Decimal("0.40")

CITIES: Final = (
    ("Pune 411001", "27"),
    ("Hyderabad 500034", "36"),
    ("Bengaluru 560038", "29"),
    ("Chennai 600017", "33"),
    ("Gurugram 122002", "06"),
    ("Kochi 682016", "32"),
)


# --------------------------------------------------------------------------------------
# Corpus generation
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Item:
    """A line to bill: catalogue SKU (or None for an out-of-catalogue charge) + scenario."""

    sku: str | None
    qty: int
    name: str | None = None  # printed description; default: canonical or a random alias
    factor: str = "1"  # unit price = ceiling x factor
    pack: int | None = None  # "(1xN)" strip of a per-TAB item; price is per strip
    tax: str | None = None  # printed GST % on taxed bills (default: the statutory slab)
    inflate: str = "0"  # added to the printed line total (arithmetic mismatch)
    rules: tuple[RuleCode, ...] = ()
    price: str | None = None  # explicit unit price (out-of-catalogue lines)


@dataclass(frozen=True, slots=True)
class BenchmarkDoc:
    doc_id: str
    category: str
    spec: BillSpec
    scanned: bool = False


@dataclass(slots=True)
class _Builder:
    rng: random.Random
    counters: Counter[str] = field(default_factory=Counter)

    def name(self, sku: str, pack: int | None) -> str:
        """Catalogue name or alias, or (with NOISE_RATE) free-form shorthand."""
        entry = CATALOGUE[sku]
        if sku in NOISY_NAMES and Decimal(self.rng.randint(0, 99)) < NOISE_RATE * 100:
            chosen = self.rng.choice(NOISY_NAMES[sku])
        else:
            chosen = self.rng.choice([entry.canonical_name, *entry.aliases])
        return f"{chosen} (1x{pack})" if pack else chosen

    def line(self, item: Item, taxed: bool) -> BillLine:
        if item.sku is None:
            assert item.name is not None and item.price is not None
            return BillLine.priced(
                item.name, item.qty, item.price, sku=None,
                tax_rate=(item.tax or "0") if taxed else None, inflate_by=item.inflate,
                rules=item.rules,
            )
        entry = CATALOGUE[item.sku]
        multiplier = Decimal(item.pack or 1)
        unit = money(entry.ceiling_price * multiplier * Decimal(item.factor))
        description = item.name or self.name(item.sku, item.pack)
        if item.name and item.pack:
            description = f"{item.name} (1x{item.pack})"
        rate = item.tax if item.tax is not None else f"{entry.expected_tax_rate.normalize():f}"
        return BillLine.priced(
            description, item.qty, str(unit), sku=item.sku,
            tax_rate=rate if taxed else None, inflate_by=item.inflate, rules=item.rules,
        )

    def doc(
        self,
        category: str,
        domain: Domain,
        items: Sequence[Item],
        *,
        admission: int | None = None,
        padding: str = "0",
        scanned: bool = False,
    ) -> BenchmarkDoc:
        self.counters[category] += 1
        doc_id = f"{category.upper().replace('_', '-')}-{self.counters[category]:02d}"
        rng = self.rng
        taxed = domain != "hospital"
        vendor = rng.choice(VENDORS[domain])
        city, state = rng.choice(CITIES)
        gstin = f"{state}AA{''.join(rng.choice('BCDFGHJKLMNPQRSTVWXZ') for _ in range(3))}" \
                f"{rng.randint(1000, 9999)}{rng.choice('ABCDEFGHJK')}1Z{rng.randint(1, 9)}"
        prefix = {"hospital": "IP", "pharmacy": "PH", "diagnostic": "DX", "auto": "WS"}[domain]
        invoice = f"{vendor[:3]}/{prefix}/2026/{rng.randint(10000, 99999)}"
        if domain == "auto":
            plate = f"KA{rng.randint(10, 99)} M{rng.choice('ABCDEFGH')} {rng.randint(1000, 9999)}"
            party = f"Vehicle: {plate}   Odometer: {rng.randint(12000, 98000)} km"
        else:
            party = f"Patient: Case {rng.randint(100, 999)}   UHID {rng.randint(1000000, 9999999)}"
        lines = tuple(self.line(item, taxed) for item in items)
        spec = BillSpec(
            key=doc_id,
            filename=f"{doc_id.lower()}.{'jpg' if scanned else 'pdf'}",
            vendor_name=vendor,
            address_line=f"Main Road, {city}   GSTIN {gstin}",
            invoice_number=invoice,
            invoice_date=date(2026, rng.randint(1, 12), rng.randint(1, 28)),
            party_line=party,
            lines=lines,
            taxed=taxed,
            admission_days=admission,
            grand_total_padding=Decimal(padding),
            category=category,
        )
        return BenchmarkDoc(doc_id=doc_id, category=category, spec=spec, scanned=scanned)


def build_corpus(seed: int = SEED) -> list[BenchmarkDoc]:
    """The 30 benchmark documents. Same seed, same corpus."""
    b = _Builder(random.Random(seed))
    it = Item  # a compact constructor for the scenario tables below
    docs: list[BenchmarkDoc] = []

    # --- clean (5): no finding expected anywhere -------------------------------------
    docs += [
        b.doc("clean", "hospital", [
            it("PR-WARD-DAY", 3), it("PR-CONSULT-SPEC", 2), it("DX-CBC", 1),
            it("PH-CEFTRI-1G-INJ", 4), it("PH-PCM-650-TAB", 1, pack=15), it("PH-NS-500-IVF", 3),
        ], admission=3),
        b.doc("clean", "hospital", [
            it("PR-ICU-DAY", 1), it("PR-WARD-DAY", 3), it("PH-ONDAN-4-INJ", 4),
            it("PH-PANTO-40-TAB", 1, pack=10), it("DX-KFT", 1), it("DX-ECG-12", 1),
            it("PH-ENOXA-40-PFS", 2),
            it(None, 1, name="Medical Records Processing Fee", price="200.00"),
        ], admission=4),
        # Retail pharmacy: gloves over the counter are legitimate (no stay, no procedure).
        b.doc("clean", "pharmacy", [
            it("PH-PCM-650-TAB", 2, pack=15), it("PH-CETIRI-10-TAB", 1, pack=10),
            it("PH-INSGLAR-100-CART", 2), it("CN-GLOVE-NITRILE-PR", 5),
            it("PH-METF-500-TAB", 3, pack=10), it("PH-AMLO-5-TAB", 1, pack=15),
        ]),
        b.doc("clean", "diagnostic", [
            it("DX-LIPID", 1), it("DX-HBA1C", 1), it("DX-THYROID", 1), it("DX-USG-ABD", 1),
            it("DX-CXR-PA", 1), it("DX-URINE-RM", 1),
        ]),
        b.doc("clean", "auto", [
            it("AL-OILSERVICE", 1), it("AP-OIL-5W30-1L", 4), it("AP-OILFILTER", 1),
            it("AP-AIRFILTER", 1), it("AP-WIPER-PAIR", 1), it("AL-AC-RECHARGE", 1),
        ]),
    ]

    # --- price_ceiling (6) ---------------------------------------------------------
    docs += [
        b.doc("price_ceiling", "hospital", [
            it("PH-PANTO-40-INJ", 4, factor="2.2", rules=(P,)),
            it("PH-AMOXCLAV-625-TAB", 2, pack=10, factor="1.4", rules=(P,)),
            it("PR-WARD-DAY", 2), it("DX-CBC", 1), it("PR-CONSULT-SPEC", 1),
        ], admission=2),
        b.doc("price_ceiling", "pharmacy", [
            it("PH-ATOR-10-TAB", 2, pack=10, factor="1.8", rules=(P,)),
            it("PH-TELMI-40-TAB", 1, pack=10),
            it("PH-AZITH-500-TAB", 1, pack=3, factor="1.5", rules=(P,)),
            it("PH-OMEP-20-CAP", 1, pack=10),
        ]),
        b.doc("price_ceiling", "hospital", [
            it("PH-CEFTRI-1G-INJ", 2, factor="3", rules=(P,)), it("PR-ER-TRIAGE", 1),
            it("PH-ONDAN-4-INJ", 2), it("PH-DICLO-75-INJ", 1, factor="4", rules=(P,)),
        ], admission=1),
        b.doc("price_ceiling", "auto", [
            it("AP-BRAKEPAD-FRT", 1, factor="1.5", rules=(P,)),
            it("AP-BATTERY-35AH", 1, factor="1.3", rules=(P,)),
            it("AL-BRAKEPAD-FRT", 1), it("AP-CABINFILTER", 1),
        ]),
        b.doc("price_ceiling", "diagnostic", [
            it("DX-MRI-BRAIN", 1, factor="1.6", rules=(P,)), it("DX-CT-CHEST", 1),
            it("DX-ECHO-2D", 1, factor="1.25", rules=(P,)), it("DX-ELECTROLYTES", 1),
        ]),
        b.doc("price_ceiling", "hospital", [
            it("PH-METRO-500-IVF", 6, factor="2", rules=(P,)), it("PH-RL-500-IVF", 4),
            it("PH-TRAMA-50-INJ", 3), it("PR-ICU-DAY", 3),
            it("DX-LFT", 1, inflate="100.00", rules=(A,)), it("PR-CONSULT-SPEC", 2),
        ], admission=3),
    ]

    # --- disguised_duplicate (5) -----------------------------------------------------
    docs += [
        b.doc("disguised_duplicate", "hospital", [
            it("DX-CBC", 1, name="Complete Blood Count (CBC)"), it("PR-WARD-DAY", 2),
            it("PR-CONSULT-SPEC", 1), it("PH-PANTO-40-INJ", 3),
            it("DX-CBC", 1, name="Hemogram", rules=(DUP,)),
        ], admission=2),
        b.doc("disguised_duplicate", "diagnostic", [
            it("DX-ECHO-2D", 1, name="2D Echocardiography"),
            it("DX-LIPID", 1, name="Lipid Profile"),
            it("DX-ECG-12", 1), it("DX-ECHO-2D", 1, name="2D Echo", rules=(DUP,)),
            it("DX-LIPID", 1, name="Serum Lipid Profile", rules=(DUP,)),
        ]),
        b.doc("disguised_duplicate", "auto", [
            it("AL-ALIGN-BAL", 1, name="Wheel Alignment & Balancing"),
            it("AP-OILFILTER", 1, name="Oil Filter Element"), it("AL-OILSERVICE", 1),
            it("AL-ALIGN-BAL", 1, name="Alignment and Balancing", rules=(DUP,)),
            it("AP-OILFILTER", 1, name="Engine Oil Filter", rules=(DUP,)),
        ]),
        # A re-dispense with a different quantity is legitimate; the identical refill is not.
        b.doc("disguised_duplicate", "hospital", [
            it("PH-ENOXA-40-PFS", 2, name="Clexane 40mg"), it("PR-WARD-DAY", 3),
            it("PH-CEFTRI-1G-INJ", 2, name="Ceftriaxone 1g Injection"), it("PR-CONSULT-SPEC", 2),
            it("PH-CEFTRI-1G-INJ", 1, name="Monocef 1g"),
            it("PH-ENOXA-40-PFS", 2, name="Enoxaparin 40mg Prefilled Syringe Injection",
              rules=(DUP,)),
        ], admission=3),
        b.doc("disguised_duplicate", "hospital", [
            it("PR-CONSULT-SPEC", 1, name="Specialist Consultation Fee"), it("PR-ER-TRIAGE", 1),
            it("DX-CXR-PA", 1, name="Digital Chest X-Ray PA View"),
            it("PR-CONSULT-SPEC", 1, name="Consultant Visit", rules=(DUP,)),
            it("DX-CXR-PA", 1, name="X-Ray Chest PA", rules=(DUP,)),
        ], admission=1),
    ]

    # --- unbundled_consumable (5) ----------------------------------------------------
    docs += [
        b.doc("unbundled_consumable", "hospital", [
            it("CN-GLOVE-NITRILE-PR", 6, rules=(U,)), it("CN-CANNULA-20G", 1, rules=(U,)),
            it("PR-WARD-DAY", 2), it("PH-NS-500-IVF", 2), it("PR-CONSULT-SPEC", 1),
        ], admission=2),
        b.doc("unbundled_consumable", "diagnostic", [
            it("PR-CONSULT-SPEC", 1, tax="0"), it("CN-SYRINGE-5ML", 3, rules=(U,)),
            it("CN-ALCOHOL-SWAB", 10, rules=(U,)), it("DX-USG-ABD", 1),
        ]),
        b.doc("unbundled_consumable", "hospital", [
            it("CN-IV-SET", 2, rules=(U,)), it("CN-MASK-3PLY", 4, rules=(U,)),
            it("PR-ER-TRIAGE", 1), it("PH-ONDAN-4-INJ", 2),
        ], admission=1),
        # The titanium bone plate is an implant (not bundled): it must not be flagged.
        b.doc("unbundled_consumable", "hospital", [
            it("CN-ECG-ELECTRODE", 1, rules=(U,)), it("DX-ECG-12", 1), it("PR-ICU-DAY", 1),
            it("PR-WARD-DAY", 2), it("CN-GAUZE-STERILE", 3, rules=(U,)), it("CN-BONEPLATE-TI", 1),
        ], admission=3),
        b.doc("unbundled_consumable", "hospital", [
            it("CN-STENT-DES", 1), it("CN-GLOVE-NITRILE-PR", 10, rules=(U,)), it("PR-ICU-DAY", 2),
            it("PR-WARD-DAY", 2), it("DX-ECHO-2D", 1), it("PR-CONSULT-SPEC", 3),
        ], admission=4),
    ]

    # --- tax_and_duration (5) --------------------------------------------------------
    docs += [
        b.doc("tax_and_duration", "diagnostic", [
            it("DX-CT-CHEST", 1, tax="18", rules=(T,)), it("DX-HBA1C", 1, tax="18", rules=(T,)),
            it("DX-URINE-RM", 1), it("DX-KFT", 1),
        ]),
        b.doc("tax_and_duration", "pharmacy", [
            it("PH-INSGLAR-100-CART", 1, tax="12", rules=(T,)), it("PH-PCM-650-TAB", 1, pack=15),
            it("PH-MONTLEVO-10-TAB", 1, pack=10, tax="18", rules=(T,)),
        ]),
        # 2 ICU + 2 ward days on a 2-day stay: the 2 excess days go to the priciest line.
        b.doc("tax_and_duration", "hospital", [
            it("PR-ICU-DAY", 2, rules=(DUR,)), it("PR-WARD-DAY", 2), it("PR-CONSULT-SPEC", 1),
            it("DX-CBC", 1),
        ], admission=2),
        b.doc("tax_and_duration", "hospital", [
            it("PR-PVTROOM-DAY", 2, rules=(DUR,)), it("PR-WARD-DAY", 3), it("PR-CONSULT-SPEC", 2),
        ], admission=3),
        b.doc("tax_and_duration", "auto", [
            it("AP-WIPER-PAIR", 1, tax="28", rules=(T,)), it("AP-CABINFILTER", 1),
            it("AL-AC-RECHARGE", 1, tax="28", rules=(T,)), it("AL-CLUTCH-RR", 2),
        ]),
    ]

    # --- rotated_scan (4): 5 degree, 150 DPI JPEG ----------------------------------
    docs += [
        b.doc("rotated_scan", "hospital", [
            it("PH-PANTO-40-INJ", 2, factor="2", rules=(P,)),
            it("DX-CBC", 1, name="Complete Blood Count (CBC)"), it("PR-WARD-DAY", 3),
            it("PR-CONSULT-SPEC", 1), it("DX-CBC", 1, name="Hemogram", rules=(DUP,)),
        ], admission=3, scanned=True),
        b.doc("rotated_scan", "auto", [
            it("AP-BRAKEPAD-FRT", 1, factor="1.4", rules=(P,)), it("AP-OILFILTER", 1),
            it("AL-ALIGN-BAL", 1), it("AL-BRAKEPAD-FRT", 1),
        ], padding="750.00", scanned=True),
        b.doc("rotated_scan", "diagnostic", [
            it("PR-CONSULT-SPEC", 1, tax="0"), it("DX-MRI-BRAIN", 1, tax="18", rules=(T,)),
            it("CN-SYRINGE-5ML", 2, rules=(U,)), it("CN-GAUZE-STERILE", 2, rules=(U,)),
            it("DX-LFT", 1, inflate="150.00", rules=(A,)),
        ], scanned=True),
        b.doc("rotated_scan", "pharmacy", [
            it("PH-PCM-650-TAB", 1, pack=15), it("PH-CETIRI-10-TAB", 1, pack=10, factor="2",
                                                rules=(P,)),
            it("CN-GLOVE-NITRILE-PR", 4),
        ], scanned=True),
    ]

    assert len(docs) == 30, len(docs)
    return docs


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------

_NORMALISE_RE: Final = re.compile(r"[^a-z0-9]+")


def _normalise(text: str) -> str:
    return _NORMALISE_RE.sub(" ", text.casefold()).strip()


def descriptions_match(expected: str, extracted: str) -> bool:
    a, b = _normalise(expected), _normalise(extracted)
    if a == b:
        return True
    ratio = Decimal(str(round(SequenceMatcher(None, a, b).ratio(), 4)))
    return ratio >= DESCRIPTION_MATCH_RATIO


def align(expected: Sequence[BillLine], extracted: Sequence[ResolvedLineItem]) -> dict[int, int]:
    """Greedy in-order alignment: extracted index -> expected index."""
    used: set[int] = set()
    mapping: dict[int, int] = {}
    for e_index, line in enumerate(expected):
        for x_index, item in enumerate(extracted):
            if x_index in used:
                continue
            if (
                item.quantity == line.quantity
                and item.line_total == line.line_total
                and descriptions_match(line.description, item.raw_description)
            ):
                used.add(x_index)
                mapping[x_index] = e_index
                break
    return mapping


def ratio(numerator: int, denominator: int) -> Decimal:
    if denominator == 0:
        return Decimal("1.0000") if numerator == 0 else Decimal("0.0000")
    return (Decimal(numerator) / Decimal(denominator)).quantize(RATIO_QUANTUM, ROUND_HALF_UP)


def f1(precision: Decimal, recall: Decimal) -> Decimal:
    if precision + recall == 0:
        return Decimal("0.0000")
    return (2 * precision * recall / (precision + recall)).quantize(RATIO_QUANTUM, ROUND_HALF_UP)


def percentile_ms(samples_ns: Sequence[int], pct: int) -> int:
    """Nearest-rank percentile in whole milliseconds (integer arithmetic)."""
    if not samples_ns:
        return 0
    ordered = sorted(samples_ns)
    rank = max(1, (pct * len(ordered) + 99) // 100)
    return (ordered[rank - 1] + NS_PER_MS // 2) // NS_PER_MS


RuleKey = tuple[str, int | str | None]


@dataclass(slots=True)
class DocResult:
    doc: BenchmarkDoc
    latency_ns: int
    error: str | None = None
    extracted: int = 0
    items_matched: int = 0
    sku_correct: int = 0
    sku_total: int = 0
    rules_expected: Counter[RuleKey] = field(default_factory=Counter)
    rules_predicted: Counter[RuleKey] = field(default_factory=Counter)
    missed_items: list[str] = field(default_factory=list)
    wrong_skus: list[dict[str, str | None]] = field(default_factory=list)
    match_methods: Counter[str] = field(default_factory=Counter)

    @property
    def rules_tp(self) -> int:
        return sum((self.rules_expected & self.rules_predicted).values())

    def as_json(self) -> dict[str, Any]:
        def keys(counter: Counter[RuleKey]) -> list[str]:
            return sorted(
                f"{code}@{'doc' if line is None else line}" for (code, line), n in counter.items()
                for _ in range(n)
            )

        return {
            "doc_id": self.doc.doc_id,
            "category": self.doc.category,
            "scanned": self.doc.scanned,
            "error": self.error,
            "latency_ms": (self.latency_ns + NS_PER_MS // 2) // NS_PER_MS,
            "items_expected": len(self.doc.spec.lines),
            "items_extracted": self.extracted,
            "items_matched": self.items_matched,
            "sku_correct": self.sku_correct,
            "sku_total": self.sku_total,
            "missed_items": self.missed_items,
            "wrong_skus": self.wrong_skus,
            "match_methods": dict(sorted(self.match_methods.items())),
            "rules_expected": keys(self.rules_expected),
            "rules_predicted": keys(self.rules_predicted),
            "rules_false_positive": keys(self.rules_predicted - self.rules_expected),
            "rules_missed": keys(self.rules_expected - self.rules_predicted),
        }


def expected_rule_keys(spec: BillSpec) -> Counter[RuleKey]:
    keys: Counter[RuleKey] = Counter()
    for index, line in enumerate(spec.lines):
        for code in line.expected_rules:
            keys[(code.value, index + 1)] += 1
    for code in spec.document_rules:
        keys[(code.value, None)] += 1
    return keys


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------


def write_documents(docs: Sequence[BenchmarkDoc], directory: Path) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for doc in docs:
        path = directory / doc.spec.filename
        data = render_scanned_jpeg(doc.spec, degrees=5.0, dpi=150) if doc.scanned else (
            render_bill_pdf(doc.spec)
        )
        path.write_bytes(data)
        paths[doc.doc_id] = path
    return paths


async def run_document(
    doc: BenchmarkDoc,
    path: Path,
    resolver: EntityResolver,
    forensics: ForensicsEngine,
    use_llm: bool | None,
) -> DocResult:
    start = time.perf_counter_ns()
    result = DocResult(doc=doc, latency_ns=0, rules_expected=expected_rule_keys(doc.spec))
    try:
        _, blocks = await asyncio.to_thread(extract_document_blocks, path)
        extraction = await extract_structured_bill(blocks, use_llm=use_llm)
        async with AsyncSessionLocal() as db:
            resolved = await resolver.resolve_batch(db, extraction.items)
        audit = forensics.audit(
            resolved,
            extraction.stated_grand_total,
            extraction.admission_days,
            extraction.currency,
            invoice_date=extraction.invoice_date,
        )
    except Exception as exc:
        result.latency_ns = time.perf_counter_ns() - start
        result.error = f"{exc.__class__.__name__}: {exc}"[:300]
        result.missed_items = [line.description for line in doc.spec.lines]
        return result
    result.latency_ns = time.perf_counter_ns() - start

    lines = doc.spec.lines
    mapping = align(lines, resolved)
    result.extracted = len(resolved)
    result.items_matched = len(mapping)
    matched_expected = set(mapping.values())
    result.missed_items = [
        line.description for index, line in enumerate(lines) if index not in matched_expected
    ]
    for item in resolved:
        result.match_methods[item.match_method.value if item.match_method else "NONE"] += 1
    for x_index, e_index in mapping.items():
        expected_sku = lines[e_index].expected_sku
        got = resolved[x_index].reference.sku_code if resolved[x_index].reference else None
        result.sku_total += 1
        if got == expected_sku:
            result.sku_correct += 1
        else:
            result.wrong_skus.append(
                {"description": resolved[x_index].raw_description, "expected": expected_sku,
                 "resolved": got}
            )

    line_to_index = {item.line_number: x for x, item in enumerate(resolved)}
    for finding in audit.findings:
        if finding.line_number is None:
            key: RuleKey = (finding.rule_code.value, None)
        else:
            x_index = line_to_index.get(finding.line_number)
            e_index = mapping.get(x_index) if x_index is not None else None
            key = (
                (finding.rule_code.value, e_index + 1)
                if e_index is not None
                else (finding.rule_code.value, f"unaligned-L{finding.line_number}")
            )
        result.rules_predicted[key] += 1
    return result


def summarise(results: Sequence[DocResult]) -> dict[str, Any]:
    expected_items = sum(len(r.doc.spec.lines) for r in results)
    extracted = sum(r.extracted for r in results)
    matched = sum(r.items_matched for r in results)
    item_p, item_r = ratio(matched, extracted), ratio(matched, expected_items)
    sku_correct = sum(r.sku_correct for r in results)
    sku_total = sum(r.sku_total for r in results)
    rules_tp = sum(r.rules_tp for r in results)
    rules_pred = sum(sum(r.rules_predicted.values()) for r in results)
    rules_exp = sum(sum(r.rules_expected.values()) for r in results)
    rule_p, rule_r = ratio(rules_tp, rules_pred), ratio(rules_tp, rules_exp)
    latencies = [r.latency_ns for r in results]
    methods: Counter[str] = Counter()
    for r in results:
        methods.update(r.match_methods)
    return {
        "documents": len(results),
        "documents_failed": sum(1 for r in results if r.error),
        "line_items": {
            "expected": expected_items,
            "extracted": extracted,
            "matched": matched,
            "precision": str(item_p),
            "recall": str(item_r),
            "f1": str(f1(item_p, item_r)),
        },
        "entity_resolution": {
            "evaluated": sku_total,
            "top1_correct": sku_correct,
            "match_methods": dict(sorted(methods.items())),
            "top1_accuracy_pct": str(
                (ratio(sku_correct, sku_total) * 100).quantize(Decimal("0.01"))
            ),
        },
        "rule_detection": {
            "expected": rules_exp,
            "predicted": rules_pred,
            "true_positive": rules_tp,
            "precision": str(rule_p),
            "recall": str(rule_r),
            "f1": str(f1(rule_p, rule_r)),
        },
        "latency_ms": {
            "p50": percentile_ms(latencies, 50),
            "p95": percentile_ms(latencies, 95),
            "max": percentile_ms(latencies, 100),
        },
    }


async def warm_up() -> int:
    """Load the OCR and embedding models once, so latencies measure steady-state work."""
    start = time.perf_counter_ns()
    await asyncio.to_thread(get_ocr_engine)
    await asyncio.to_thread(get_embedding_service().embed_text, "warm up")
    return time.perf_counter_ns() - start


async def run(args: argparse.Namespace) -> dict[str, Any]:
    use_llm = {"auto": None, "deterministic": False, "claude": True}[args.extractor]
    if use_llm is True and not settings.llm_enabled:
        raise SystemExit("--extractor claude needs ANTHROPIC_API_KEY")
    mode = "deterministic" if use_llm is False else describe_mode()
    if use_llm is True:
        mode = f"claude:{settings.CLAUDE_MODEL}"

    docs = build_corpus(args.seed)
    resolver, forensics = EntityResolver(), ForensicsEngine()
    with tempfile.TemporaryDirectory(prefix="veritas-bench-") as scratch:
        directory = Path(args.docs_dir) if args.docs_dir else Path(scratch)
        paths = write_documents(docs, directory)
        warm_ns = await warm_up()
        results = [
            await run_document(doc, paths[doc.doc_id], resolver, forensics, use_llm)
            for doc in docs
        ]
    await engine.dispose()

    by_category = {
        category: summarise([r for r in results if r.doc.category == category])
        for category in CATEGORIES
    }
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "seed": args.seed,
        "extraction_mode": mode,
        "corpus": {c: sum(1 for d in docs if d.category == c) for c in CATEGORIES},
        "warm_up_ms": (warm_ns + NS_PER_MS // 2) // NS_PER_MS,
        "overall": summarise(results),
        "by_category": by_category,
        "documents": [r.as_json() for r in results],
    }


def markdown_summary(report: dict[str, Any]) -> str:
    o = report["overall"]
    li, er, rd, lat = o["line_items"], o["entity_resolution"], o["rule_detection"], o["latency_ms"]
    out = [
        f"## Veritas Bill benchmark ({o['documents']} documents, extraction: "
        f"{report['extraction_mode']})",
        "",
        "| Metric | Precision | Recall | F1 | Detail |",
        "|---|---:|---:|---:|---|",
        f"| Line-item extraction | {li['precision']} | {li['recall']} | {li['f1']} | "
        f"{li['matched']}/{li['expected']} lines matched, {li['extracted']} extracted |",
        f"| Forensic rule detection | {rd['precision']} | {rd['recall']} | {rd['f1']} | "
        f"{rd['true_positive']}/{rd['expected']} findings, {rd['predicted']} raised |",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Entity resolution top-1 SKU accuracy | {er['top1_accuracy_pct']}% "
        f"({er['top1_correct']}/{er['evaluated']}) |",
        f"| Resolver tier used | "
        f"{', '.join(f'{k} {v}' for k, v in er['match_methods'].items())} |",
        f"| End-to-end latency p50 | {lat['p50']} ms |",
        f"| End-to-end latency p95 | {lat['p95']} ms |",
        f"| Documents failed | {o['documents_failed']} |",
        "",
        "| Category | Docs | Item F1 | SKU top-1 | Rule P | Rule R | p50 ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for category, summary in report["by_category"].items():
        out.append(
            f"| {category} | {summary['documents']} | {summary['line_items']['f1']} | "
            f"{summary['entity_resolution']['top1_accuracy_pct']}% | "
            f"{summary['rule_detection']['precision']} | {summary['rule_detection']['recall']} | "
            f"{summary['latency_ms']['p50']} |"
        )
    problems = [
        d for d in report["documents"]
        if d["error"] or d["missed_items"] or d["wrong_skus"]
        or d["rules_false_positive"] or d["rules_missed"]
    ]
    if problems:
        out += ["", "Documents with misses:", ""]
        for d in problems:
            details = []
            if d["error"]:
                details.append(f"error: {d['error']}")
            if d["missed_items"]:
                details.append(f"missed lines: {d['missed_items']}")
            if d["wrong_skus"]:
                details.append(f"wrong SKUs: {d['wrong_skus']}")
            if d["rules_missed"]:
                details.append(f"rules missed: {d['rules_missed']}")
            if d["rules_false_positive"]:
                details.append(f"false positives: {d['rules_false_positive']}")
            out.append(f"- {d['doc_id']}: " + "; ".join(details))
    return "\n".join(out)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--extractor", choices=("auto", "deterministic", "claude"), default="auto",
        help="auto follows ANTHROPIC_API_KEY, like the worker (default)",
    )
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--docs-dir", help="keep the generated documents in this directory")
    parser.add_argument("--output", default=str(REPORT_PATH), help="JSON report path")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    report = asyncio.run(run(args))
    Path(args.output).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(markdown_summary(report))
    print(f"\nWrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
