"""Curated reference catalogue: regulated ceiling prices and expected tax rates.

Every entry is the deterministic ground truth that the forensics engine compares bills against.
Prices are `Decimal` (never float), quoted per `unit_of_measure`:
* TAB  : one tablet or capsule-equivalent dose unit sold loose from a strip.
* VIAL : one vial or ampoule.
* UNIT : one piece, bottle, cartridge, set or service occurrence.
* TEST : one diagnostic test or panel.
* DAY  : one bed-day.
* HOUR : one hour of standard labour.

The ceilings and tax rates are realistic, seed-grade values modelled on the structure of the
NPPA/DPCO ceiling-price notifications, the CGHS rate list and OEM labour schedules. Before
production use, replace them with the current official notifications for your jurisdiction.
The `regulatory_source` value names the schedule each figure belongs to.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final

from app.models.forensics import ItemCategory, UnitOfMeasure

NPPA_DPCO: Final = "NPPA_DPCO_2025"
CGHS_RATE: Final = "CGHS_RATE_2025"
NPPA_DEVICE: Final = "NPPA_MEDICAL_DEVICE_2025"
OEM_RATE: Final = "OEM_STANDARD_RATE_2025"


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    sku_code: str
    canonical_name: str
    category: ItemCategory
    unit_of_measure: UnitOfMeasure
    ceiling_price: Decimal
    expected_tax_rate: Decimal
    regulatory_source: str
    aliases: tuple[str, ...] = field(default_factory=tuple)
    is_bundled_item: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.ceiling_price, Decimal) or not isinstance(
            self.expected_tax_rate, Decimal
        ):
            raise TypeError(f"{self.sku_code}: prices and tax rates must be Decimal")
        if self.ceiling_price < 0 or self.ceiling_price != self.ceiling_price.quantize(
            Decimal("0.01")
        ):
            raise ValueError(f"{self.sku_code}: ceiling_price must be >= 0 with 2 decimals")
        if not Decimal("0") <= self.expected_tax_rate <= Decimal("100"):
            raise ValueError(f"{self.sku_code}: expected_tax_rate must be within [0, 100]")

    @property
    def search_text(self) -> str:
        """The string embedded for semantic retrieval."""
        return f"{self.canonical_name} | {' | '.join(self.aliases)} | {self.category.value}"


def _d(value: str) -> Decimal:
    return Decimal(value)


_PH = ItemCategory.PHARMACY
_DX = ItemCategory.DIAGNOSTIC
_CN = ItemCategory.CONSUMABLE
_PR = ItemCategory.PROCEDURE
_AL = ItemCategory.AUTO_LABOR
_AP = ItemCategory.AUTO_PART
_U = UnitOfMeasure

# --------------------------------------------------------------------------------------
# PHARMACY: NPPA / DPCO ceiling prices (25). GST 5%: the 56th GST Council moved medicines
# (HSN 3003/3004) from 12% to 5% from 22 Sept 2025 (bills dated earlier may carry 12%;
# see `app.forensics.rules.statutory_tax_rate`).
# --------------------------------------------------------------------------------------

PHARMACY_ITEMS: Final[tuple[CatalogEntry, ...]] = (
    CatalogEntry(
        "PH-AMOXCLAV-625-TAB", "Amoxicillin 500mg + Clavulanic Acid 125mg Tablet", _PH, _U.TAB,
        _d("20.40"), _d("5.00"), NPPA_DPCO,
        ("Augmentin 625 Duo", "Moxikind-CV 625", "Clavam 625"),
    ),
    CatalogEntry(
        "PH-PCM-650-TAB", "Paracetamol 650mg Tablet", _PH, _U.TAB,
        _d("2.04"), _d("5.00"), NPPA_DPCO, ("Dolo 650", "Calpol 650"),
    ),
    CatalogEntry(
        "PH-PCM-500-TAB", "Paracetamol 500mg Tablet", _PH, _U.TAB,
        _d("1.12"), _d("5.00"), NPPA_DPCO, ("Crocin 500", "Calpol 500"),
    ),
    CatalogEntry(
        "PH-PANTO-40-INJ", "Pantoprazole 40mg Injection", _PH, _U.VIAL,
        _d("52.80"), _d("5.00"), NPPA_DPCO, ("Pan 40 IV", "Pantocid IV", "Inj Pantop 40"),
    ),
    CatalogEntry(
        "PH-PANTO-40-TAB", "Pantoprazole 40mg Tablet", _PH, _U.TAB,
        _d("7.38"), _d("5.00"), NPPA_DPCO, ("Pan 40", "Pantocid 40"),
    ),
    CatalogEntry(
        "PH-ATOR-10-TAB", "Atorvastatin 10mg Tablet", _PH, _U.TAB,
        _d("5.15"), _d("5.00"), NPPA_DPCO, ("Atorva 10", "Lipitor 10", "Storvas 10"),
    ),
    CatalogEntry(
        "PH-METF-500-TAB", "Metformin 500mg Tablet", _PH, _U.TAB,
        _d("1.79"), _d("5.00"), NPPA_DPCO, ("Glycomet 500", "Glyciphage 500"),
    ),
    CatalogEntry(
        "PH-CEFTRI-1G-INJ", "Ceftriaxone 1g Injection", _PH, _U.VIAL,
        _d("55.86"), _d("5.00"), NPPA_DPCO,
        ("Monocef 1g", "Inj Ceftriaxone 1000mg", "Cefaxone 1g"),
    ),
    CatalogEntry(
        "PH-AZITH-500-TAB", "Azithromycin 500mg Tablet", _PH, _U.TAB,
        _d("22.19"), _d("5.00"), NPPA_DPCO, ("Azithral 500", "Azee 500"),
    ),
    CatalogEntry(
        "PH-ONDAN-4-INJ", "Ondansetron 4mg Injection", _PH, _U.VIAL,
        _d("9.68"), _d("5.00"), NPPA_DPCO, ("Emeset 4mg IV", "Zofer 4mg Inj"),
    ),
    CatalogEntry(
        "PH-ONDAN-4-TAB", "Ondansetron 4mg Tablet", _PH, _U.TAB,
        _d("5.50"), _d("5.00"), NPPA_DPCO, ("Emeset 4 Tab", "Ondem 4"),
    ),
    CatalogEntry(
        "PH-INSGLAR-100-CART", "Insulin Glargine 100IU/ml Cartridge", _PH, _U.UNIT,
        _d("590.00"), _d("5.00"), NPPA_DPCO, ("Lantus 100IU Cartridge", "Basalog Refill"),
    ),
    CatalogEntry(
        "PH-AMLO-5-TAB", "Amlodipine 5mg Tablet", _PH, _U.TAB,
        _d("2.52"), _d("5.00"), NPPA_DPCO, ("Amlong 5", "Amlopres 5"),
    ),
    CatalogEntry(
        "PH-TELMI-40-TAB", "Telmisartan 40mg Tablet", _PH, _U.TAB,
        _d("6.10"), _d("5.00"), NPPA_DPCO, ("Telma 40", "Telmikind 40"),
    ),
    CatalogEntry(
        "PH-CETIRI-10-TAB", "Cetirizine 10mg Tablet", _PH, _U.TAB,
        _d("1.80"), _d("5.00"), NPPA_DPCO, ("Cetzine 10", "Okacet 10"),
    ),
    CatalogEntry(
        "PH-OMEP-20-CAP", "Omeprazole 20mg Capsule", _PH, _U.TAB,
        _d("2.33"), _d("5.00"), NPPA_DPCO, ("Omez 20", "Ocid 20"),
    ),
    CatalogEntry(
        "PH-IBU-400-TAB", "Ibuprofen 400mg Tablet", _PH, _U.TAB,
        _d("1.08"), _d("5.00"), NPPA_DPCO, ("Brufen 400", "Ibugesic 400"),
    ),
    CatalogEntry(
        "PH-DICLO-75-INJ", "Diclofenac Sodium 75mg Injection", _PH, _U.VIAL,
        _d("7.20"), _d("5.00"), NPPA_DPCO, ("Voveran 75 Inj", "Dynapar AQ 75"),
    ),
    CatalogEntry(
        "PH-METRO-500-IVF", "Metronidazole 500mg/100ml IV Infusion", _PH, _U.UNIT,
        _d("22.60"), _d("5.00"), NPPA_DPCO, ("Metrogyl IV 100ml", "Flagyl IV Infusion"),
    ),
    CatalogEntry(
        "PH-NS-500-IVF", "Sodium Chloride 0.9% IV Infusion 500ml", _PH, _U.UNIT,
        _d("30.50"), _d("5.00"), NPPA_DPCO, ("Normal Saline 500ml", "NS 500ml"),
    ),
    CatalogEntry(
        "PH-D5-500-IVF", "Dextrose 5% IV Infusion 500ml", _PH, _U.UNIT,
        _d("29.80"), _d("5.00"), NPPA_DPCO, ("D5W 500ml", "Glucose 5% 500ml"),
    ),
    CatalogEntry(
        "PH-RL-500-IVF", "Ringer Lactate IV Infusion 500ml", _PH, _U.UNIT,
        _d("32.40"), _d("5.00"), NPPA_DPCO, ("RL 500ml", "Ringers Lactate 500ml"),
    ),
    CatalogEntry(
        "PH-ENOXA-40-PFS", "Enoxaparin 40mg Prefilled Syringe Injection", _PH, _U.UNIT,
        _d("330.00"), _d("5.00"), NPPA_DPCO, ("Clexane 40mg", "Lonopin 40"),
    ),
    CatalogEntry(
        "PH-MONTLEVO-10-TAB", "Montelukast 10mg + Levocetirizine 5mg Tablet", _PH, _U.TAB,
        _d("9.70"), _d("5.00"), NPPA_DPCO, ("Montair LC", "Montek LC"),
    ),
    CatalogEntry(
        "PH-TRAMA-50-INJ", "Tramadol 50mg/ml Injection", _PH, _U.VIAL,
        _d("9.40"), _d("5.00"), NPPA_DPCO, ("Contramal 50mg Inj", "Tramazac Inj"),
    ),
)

# --------------------------------------------------------------------------------------
# DIAGNOSTIC: CGHS package rates, GST-exempt healthcare services (15)
# --------------------------------------------------------------------------------------

DIAGNOSTIC_ITEMS: Final[tuple[CatalogEntry, ...]] = tuple(
    CatalogEntry(sku, name, _DX, _U.TEST, _d(price), _d("0.00"), CGHS_RATE, aliases)
    for sku, name, price, aliases in (
        ("DX-CBC", "Complete Blood Count (CBC)", "150.00", ("Hemogram", "Complete Haemogram")),
        ("DX-LFT", "Liver Function Test (LFT)", "250.00", ("LFT Panel", "Hepatic Function Panel")),
        ("DX-KFT", "Kidney Function Test (KFT)", "250.00", ("Renal Function Test", "RFT")),
        ("DX-LIPID", "Lipid Profile", "200.00", ("Lipid Panel", "Serum Lipid Profile")),
        (
            "DX-HBA1C", "HbA1c Glycosylated Hemoglobin", "200.00",
            ("HbA1c", "Glycated Haemoglobin"),
        ),
        (
            "DX-THYROID", "Thyroid Profile (T3 T4 TSH)", "250.00",
            ("Thyroid Function Test", "TFT"),
        ),
        ("DX-MRI-BRAIN", "MRI Brain Plain", "2500.00", ("MRI Brain Without Contrast",)),
        ("DX-CT-CHEST", "CT Scan Chest", "2000.00", ("CT Thorax Plain", "HRCT Chest")),
        (
            "DX-USG-ABD", "Ultrasound Whole Abdomen", "650.00",
            ("USG Whole Abdomen", "USG Abdomen and Pelvis"),
        ),
        ("DX-ECHO-2D", "2D Echocardiography", "1200.00", ("2D Echo", "Echo Color Doppler")),
        ("DX-CXR-PA", "Digital Chest X-Ray PA View", "180.00", ("CXR PA View", "X-Ray Chest PA")),
        (
            "DX-RTPCR-VIRAL", "RT-PCR Viral Panel", "1500.00",
            ("Respiratory Viral PCR Panel", "Viral RT-PCR"),
        ),
        ("DX-ECG-12", "Electrocardiogram 12-Lead (ECG)", "100.00", ("ECG", "EKG 12 Lead")),
        (
            "DX-ELECTROLYTES", "Serum Electrolytes (Na K Cl)", "180.00",
            ("Electrolytes Panel", "S Electrolytes"),
        ),
        (
            "DX-URINE-RM", "Urine Routine and Microscopy", "60.00",
            ("Urine R/M", "Urine Analysis Routine"),
        ),
    )
)

# --------------------------------------------------------------------------------------
# CONSUMABLE: NPPA medical-device ceilings (10). Routine nursing items are bundled into
# room/procedure charges and must not be billed separately; implants are not bundled.
# GST 5% from 22 Sept 2025 (dressings HSN 3005/3006, devices 9018-9022; previously 12%).
# --------------------------------------------------------------------------------------

CONSUMABLE_ITEMS: Final[tuple[CatalogEntry, ...]] = (
    CatalogEntry(
        "CN-GLOVE-NITRILE-PR", "Sterile Nitrile Examination Gloves (Pair)", _CN, _U.UNIT,
        _d("18.00"), _d("5.00"), NPPA_DEVICE, ("Nitrile Gloves", "Exam Gloves Pair"), True,
    ),
    CatalogEntry(
        "CN-SYRINGE-5ML", "Disposable Syringe 5ml with Needle", _CN, _U.UNIT,
        _d("8.00"), _d("5.00"), NPPA_DEVICE, ("Dispovan 5ml", "5ml Syringe"), True,
    ),
    CatalogEntry(
        "CN-CANNULA-20G", "IV Cannula 20G", _CN, _U.UNIT,
        _d("45.00"), _d("5.00"), NPPA_DEVICE, ("Venflon 20G", "IV Cannula Pink 20G"), True,
    ),
    CatalogEntry(
        "CN-GAUZE-STERILE", "Surgical Gauze Swab Sterile Pack", _CN, _U.UNIT,
        _d("25.00"), _d("5.00"), NPPA_DEVICE, ("Gauze Pack", "Sterile Gauze Swabs"), True,
    ),
    CatalogEntry(
        "CN-ALCOHOL-SWAB", "Alcohol Prep Swab", _CN, _U.UNIT,
        _d("2.00"), _d("5.00"), NPPA_DEVICE, ("Spirit Swab", "Isopropyl Alcohol Swab"), True,
    ),
    CatalogEntry(
        "CN-ECG-ELECTRODE", "ECG Chest Electrodes (Set)", _CN, _U.UNIT,
        _d("60.00"), _d("5.00"), NPPA_DEVICE, ("ECG Electrodes", "Chest Leads Set"), True,
    ),
    CatalogEntry(
        "CN-MASK-3PLY", "Surgical Face Mask 3-Ply", _CN, _U.UNIT,
        _d("5.00"), _d("5.00"), NPPA_DEVICE, ("3 Ply Mask", "Disposable Face Mask"), True,
    ),
    CatalogEntry(
        "CN-IV-SET", "IV Infusion Administration Set", _CN, _U.UNIT,
        _d("30.00"), _d("5.00"), NPPA_DEVICE, ("IV Drip Set", "Infusion Set"), True,
    ),
    CatalogEntry(
        "CN-STENT-DES", "Drug Eluting Coronary Stent", _CN, _U.UNIT,
        _d("38933.00"), _d("5.00"), NPPA_DEVICE,
        ("DES Stent", "Everolimus Eluting Stent"), False,
    ),
    CatalogEntry(
        "CN-BONEPLATE-TI", "Orthopedic Titanium Bone Plate", _CN, _U.UNIT,
        _d("12500.00"), _d("5.00"), NPPA_DEVICE,
        ("Titanium Locking Plate", "Ortho Bone Plate"), False,
    ),
)

# --------------------------------------------------------------------------------------
# PROCEDURE: room, ICU and consultation charges (5). Healthcare services are GST-exempt,
# except non-ICU rooms above the room-rent threshold, which attract 5%.
# --------------------------------------------------------------------------------------

PROCEDURE_ITEMS: Final[tuple[CatalogEntry, ...]] = (
    CatalogEntry(
        "PR-ICU-DAY", "ICU Bed Charges per Day", _PR, _U.DAY,
        _d("5400.00"), _d("0.00"), CGHS_RATE, ("ICU Charges", "Intensive Care Unit Bed Day"),
    ),
    CatalogEntry(
        "PR-WARD-DAY", "General Ward Bed Charges per Day", _PR, _U.DAY,
        _d("1500.00"), _d("0.00"), CGHS_RATE, ("General Ward Charges", "Ward Bed Day"),
    ),
    CatalogEntry(
        "PR-PVTROOM-DAY", "Private Single Room Charges per Day", _PR, _U.DAY,
        _d("6000.00"), _d("5.00"), CGHS_RATE, ("Private Room Rent", "Single Room Charges"),
    ),
    CatalogEntry(
        "PR-CONSULT-SPEC", "Specialist Consultation Fee", _PR, _U.UNIT,
        _d("350.00"), _d("0.00"), CGHS_RATE, ("Consultant Visit", "Specialist Visit Charges"),
    ),
    CatalogEntry(
        "PR-ER-TRIAGE", "Emergency Room Triage Fee", _PR, _U.UNIT,
        _d("500.00"), _d("0.00"), CGHS_RATE, ("Emergency Charges", "Casualty Registration"),
    ),
)

# --------------------------------------------------------------------------------------
# AUTO_LABOR / AUTO_PART: OEM standard rates, 18% GST (12)
# --------------------------------------------------------------------------------------

AUTO_ITEMS: Final[tuple[CatalogEntry, ...]] = (
    CatalogEntry(
        "AL-BRAKEPAD-FRT", "Front Brake Pad Set Replacement Labor", _AL, _U.HOUR,
        _d("650.00"), _d("18.00"), OEM_RATE,
        ("R&R Front Brake Pads", "Frt Brk Pad Labour"),
    ),
    CatalogEntry(
        "AL-OILSERVICE", "Engine Oil & Filter Service Labor", _AL, _U.HOUR,
        _d("500.00"), _d("18.00"), OEM_RATE, ("Periodic Oil Change Labour", "Oil Service Labour"),
    ),
    CatalogEntry(
        "AL-ALIGN-BAL", "Wheel Alignment & Balancing", _AL, _U.UNIT,
        _d("800.00"), _d("18.00"), OEM_RATE, ("3D Wheel Alignment", "Alignment and Balancing"),
    ),
    CatalogEntry(
        "AL-AC-RECHARGE", "AC Gas Refrigerant Recharge", _AL, _U.UNIT,
        _d("1800.00"), _d("18.00"), OEM_RATE, ("AC Gas Top Up R134a", "AC Gas Filling"),
    ),
    CatalogEntry(
        "AL-CLUTCH-RR", "Clutch Assembly Replacement Labor", _AL, _U.HOUR,
        _d("750.00"), _d("18.00"), OEM_RATE, ("Clutch Overhaul Labour", "R&R Clutch Assy"),
    ),
    CatalogEntry(
        "AP-BRAKEPAD-FRT", "Front Brake Pad Set (OEM)", _AP, _U.UNIT,
        _d("2800.00"), _d("18.00"), OEM_RATE, ("Frt Brake Pad Kit", "Disc Pad Set Front"),
    ),
    CatalogEntry(
        "AP-OIL-5W30-1L", "Fully Synthetic Engine Oil 5W30 (1L)", _AP, _U.UNIT,
        _d("720.00"), _d("18.00"), OEM_RATE, ("Syn Eng Oil 5W30 1L", "Engine Oil 5W-30 1 Litre"),
    ),
    CatalogEntry(
        "AP-OILFILTER", "Oil Filter Element", _AP, _U.UNIT,
        _d("350.00"), _d("18.00"), OEM_RATE, ("Oil Filt", "Engine Oil Filter"),
    ),
    CatalogEntry(
        "AP-AIRFILTER", "Air Filter Element", _AP, _U.UNIT,
        _d("550.00"), _d("18.00"), OEM_RATE, ("Air Filt", "Engine Air Filter"),
    ),
    CatalogEntry(
        "AP-CABINFILTER", "Cabin Pollen Filter", _AP, _U.UNIT,
        _d("650.00"), _d("18.00"), OEM_RATE, ("AC Cabin Filter", "Pollen Filter"),
    ),
    CatalogEntry(
        "AP-WIPER-PAIR", "Wiper Blade Pair", _AP, _U.UNIT,
        _d("900.00"), _d("18.00"), OEM_RATE, ("Wiper Blade Set", "Front Wiper Blades"),
    ),
    CatalogEntry(
        "AP-BATTERY-35AH", "Lead Acid Car Battery 12V 35Ah", _AP, _U.UNIT,
        _d("5500.00"), _d("18.00"), OEM_RATE, ("Car Battery 35Ah", "Automotive Battery 12V"),
    ),
)

REFERENCE_CATALOG: Final[tuple[CatalogEntry, ...]] = (
    PHARMACY_ITEMS + DIAGNOSTIC_ITEMS + CONSUMABLE_ITEMS + PROCEDURE_ITEMS + AUTO_ITEMS
)


def _assert_unique_skus(entries: tuple[CatalogEntry, ...]) -> None:
    seen: set[str] = set()
    for entry in entries:
        if entry.sku_code in seen:
            raise ValueError(f"duplicate sku_code in reference catalogue: {entry.sku_code}")
        seen.add(entry.sku_code)


_assert_unique_skus(REFERENCE_CATALOG)
