"""Deterministic text normalisation for bill line descriptions.

These are pure functions with no I/O, no randomness and no model calls. Given the same input
they always return the same output, so entity resolution stays reproducible.

* `expand_domain_abbreviations`: upper-case, strip receipt noise (batch/expiry/HSN/GST/MRP
  annotations and pack-size annotations), normalise punctuation and expand medical and
  automotive shorthand into full words.
* `extract_dosage_tokens`: strength/spec tokens such as `{"625mg"}` or `{"5w30"}`, in
  canonical units (g -> mg, l -> ml).
* `extract_pack_multiplier`: how many base units one billed "unit" holds (`"1x10"` -> 10).
* `dosages_conflict`: whether two descriptions name different strengths of the same unit.
* `normalize_match_key`: the key used for exact name/alias lookup. It has an identical SQL
  twin (`MATCH_KEY_SQL_PATTERN`) so Python and PostgreSQL normalise the same way.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Final

# --------------------------------------------------------------------------------------
# Abbreviation dictionaries (whole-word, applied in a single pass)
# --------------------------------------------------------------------------------------

MEDICAL_ABBREVIATIONS: Final[dict[str, str]] = {
    "TAB": "TABLET",
    "TABS": "TABLETS",
    "CAP": "CAPSULE",
    "CAPS": "CAPSULES",
    "INJ": "INJECTION",
    "SYP": "SYRUP",
    "OINT": "OINTMENT",
    "SOLN": "SOLUTION",
    "IV": "INTRAVENOUS",
    "IM": "INTRAMUSCULAR",
    "CBC": "COMPLETE BLOOD COUNT",
    "LFT": "LIVER FUNCTION TEST",
    "KFT": "KIDNEY FUNCTION TEST",
    "RFT": "RENAL FUNCTION TEST",
    "USG": "ULTRASOUND",
    "ECG": "ELECTROCARDIOGRAM",
    "CXR": "CHEST X-RAY",
    "OT": "OPERATION THEATRE",
    "ICU": "INTENSIVE CARE UNIT",
}

AUTOMOTIVE_ABBREVIATIONS: Final[dict[str, str]] = {
    "ASSY": "ASSEMBLY",
    "BRK": "BRAKE",
    "FRT": "FRONT",
    "RR": "REAR",
    "ENG": "ENGINE",
    "SYN": "SYNTHETIC",
    "FILT": "FILTER",
}

ABBREVIATIONS: Final[dict[str, str]] = {**MEDICAL_ABBREVIATIONS, **AUTOMOTIVE_ABBREVIATIONS}

# Custom word boundaries: `\b` treats "-" and "/" as boundaries too, which is what we want, but
# it also splits "5W30" from nothing. Look-arounds on [A-Z0-9] keep "TAB" out of "TABLET".
_ABBREV_RE: Final = re.compile(
    r"(?<![A-Z0-9])("
    + "|".join(re.escape(k) for k in sorted(ABBREVIATIONS, key=len, reverse=True))
    + r")(?![A-Z0-9])"
)
_REMOVE_AND_REPLACE_RE: Final = re.compile(r"(?<![A-Z0-9])R\s*&\s*R(?![A-Z0-9])")

# --------------------------------------------------------------------------------------
# Receipt noise (batch numbers, expiry, tax codes, MRP)
# --------------------------------------------------------------------------------------

NOISE_TOKENS: Final = ("BATCH", "EXPIRY", "EXP", "HSN", "SAC", "CGST", "SGST", "IGST", "GST", "MRP")

_NOISE_RE: Final = re.compile(
    r"(?<![A-Z0-9])(?:" + "|".join(NOISE_TOKENS) + r")(?![A-Z0-9])"
    r"(?:\s*(?:NO|DT|DATE)(?![A-Z0-9])\.?)?"  # "BATCH NO", "EXP DT"
    r"\s*[:#.\-]?\s*"
    r"(?:(?:RS\.?|INR|₹)\s*)?"  # "MRP: Rs. 250"
    r"(?:[A-Z]{0,4}\d[A-Z0-9/.\-%]*)?",  # the annotation's value, if any: "AB1234", "12/26"
    re.IGNORECASE,
)

# --------------------------------------------------------------------------------------
# Pack-size annotations
# --------------------------------------------------------------------------------------

PACK_MULTIPLIER_MIN: Final = 1
PACK_MULTIPLIER_MAX: Final = 500
# Descriptions are capped before any regex runs, so no pattern sees unbounded input.
DESCRIPTION_MAX_CHARS: Final = 500

# "10x10 cm" gauze or "2 x 2 in" dressings are dimensions, not pack counts.
_DIMENSION_AFTER: Final = (
    r"(?!\s*(?:cm|mm|m|in|inch|inches|ft|mtr|mtrs|meters?|metres?)\b|\s*[\"″])"
)

_COUNT_WORDS: Final = (
    r"(?:tabs?|tablets?|caps?|capsules?|nos?|pcs?|pieces|units?|vials?|amps?|ampoules?|sachets?)"
)

# Ordered by specificity. Each pattern's groups are multiplied together.
_PACK_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # "1x10", "1 X 10", "1*10", "10×10" (not "10x10 cm")
    re.compile(
        r"(?<![\w.])(\d{1,3})\s*[x×*]\s*(\d{1,3})(?![\w.])" + _DIMENSION_AFTER, re.IGNORECASE
    ),
    # "strip of 10", "pack of 15", "box of 6", "cartridge of 5"
    re.compile(
        r"\b(?:strips?|packs?|box(?:es)?|bottles?|cartons?|packets?|pkts?|blisters?|cartridges?"
        r"|vials?|ampoules?|amps?|tubes?|sachets?|pens?)\s+of\s+(\d{1,3})\b(?![.,]\d)"
        + _DIMENSION_AFTER,
        re.IGNORECASE,
    ),
    # "(10 tabs)", "( 15 caps )"
    re.compile(r"\(\s*(\d{1,3})\s*" + _COUNT_WORDS + r"\s*\)", re.IGNORECASE),
    # "10's", "10’s"
    re.compile(r"(?<![\w.])(\d{1,3})\s*['’]s\b", re.IGNORECASE),
    # "10s"
    re.compile(r"(?<![\w.])(\d{1,3})s(?![\w])", re.IGNORECASE),
)

# --------------------------------------------------------------------------------------
# Dosage / strength tokens
# --------------------------------------------------------------------------------------

_DOSAGE_RE: Final = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*(mcg|mg|gm|g|ml|l|iu|%|w\d{2})(?![a-z0-9])",
    re.IGNORECASE,
)
_SAE_GRADE_FIX_RE: Final = re.compile(r"(?<![\w.])(\d{1,2})\s*W\s*-\s*(\d{2})(?![\w])", re.I)
_BARE_NUMBER_RE: Final = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.]|\s*" + _COUNT_WORDS + r"\b)", re.IGNORECASE
)

# A bare strength ("DOLO 650", "AUGMENTIN 625") is only read as milligrams when the line
# also names a dose form. Without one, "3" in "3-PLY MASK" or "2" in "2D ECHO" stays a number.
_DOSE_FORM_RE: Final = re.compile(
    r"(?<![A-Z0-9])(?:TAB|TABS|TABLETS?|CAP|CAPS|CAPSULES?|INJ|INJECTION|IV|INTRAVENOUS|IM|"
    r"INTRAMUSCULAR|SYP|SYRUP|SUSP|SUSPENSION|DROPS?)(?![A-Z0-9])",
    re.IGNORECASE,
)

_UNIT_CANON: Final[dict[str, tuple[str, Decimal]]] = {
    "mg": ("mg", Decimal(1)),
    "gm": ("mg", Decimal(1000)),
    "g": ("mg", Decimal(1000)),
    "mcg": ("mcg", Decimal(1)),
    "ml": ("ml", Decimal(1)),
    "l": ("ml", Decimal(1000)),
    "iu": ("iu", Decimal(1)),
    "%": ("%", Decimal(1)),
}
_TOKEN_SPLIT_RE: Final = re.compile(r"^(\d+(?:\.\d+)?)(mcg|mg|ml|iu|%)$")

# --------------------------------------------------------------------------------------
# Generic cleanup
# --------------------------------------------------------------------------------------

_DISALLOWED_CHARS_RE: Final = re.compile(r"[^A-Z0-9+%./\- ]+")
_WS_RE: Final = re.compile(r"\s+")
_DANGLING_PUNCT_RE: Final = re.compile(r"(?<![A-Z0-9])[./\-]+|[./\-]+(?![A-Z0-9])")

# Exact-lookup key. Keep the two definitions identical.
MATCH_KEY_SQL_PATTERN: Final = "[^a-z0-9+%]+"
_MATCH_KEY_RE: Final = re.compile(MATCH_KEY_SQL_PATTERN)


def _collapse(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _cap(raw: str | None) -> str:
    return (raw or "")[:DESCRIPTION_MAX_CHARS]


def strip_noise_tokens(raw: str) -> str:
    """Remove batch/expiry/HSN/GST/MRP annotations (with their values). Returns upper case."""
    return _collapse(_NOISE_RE.sub(" ", _cap(raw).upper()))


def strip_pack_annotations(raw: str) -> str:
    """Remove pack-size annotations such as "(1X10)", "10'S" or "STRIP OF 10"."""
    text = _cap(raw)
    for pattern in _PACK_PATTERNS:
        text = pattern.sub(" ", text)
    return _collapse(text.replace("()", " "))


def clean_description(raw: str) -> str:
    """Upper-case and drop noise and pack annotations. No abbreviation expansion."""
    return strip_pack_annotations(strip_noise_tokens(raw))


def expand_domain_abbreviations(raw: str) -> str:
    """Normalise a raw line description and expand domain shorthand into full words.

    >>> expand_domain_abbreviations("Inj. Pantop 40 IV  BATCH: AB12 EXP 12/26")
    'INJECTION PANTOP 40 INTRAVENOUS'
    >>> expand_domain_abbreviations("FRT BRK PAD ASSY R&R")
    'FRONT BRAKE PAD ASSEMBLY REMOVE AND REPLACE'
    """
    text = strip_pack_annotations(strip_noise_tokens(raw))
    text = _SAE_GRADE_FIX_RE.sub(r"\1W\2", text)  # "5W-30" -> "5W30"
    text = _REMOVE_AND_REPLACE_RE.sub(" REMOVE AND REPLACE ", text)
    text = text.replace("&", " AND ")
    text = _DISALLOWED_CHARS_RE.sub(" ", text)
    text = _DANGLING_PUNCT_RE.sub(" ", text)
    text = _collapse(text)
    return _ABBREV_RE.sub(lambda m: ABBREVIATIONS[m.group(1)], text)


def _format_amount(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _canonical_token(number: str, unit: str) -> str | None:
    unit = unit.lower()
    if unit.startswith("w") and len(unit) == 3:
        return f"{int(number)}w{unit[1:]}" if number.isdigit() else None
    canon = _UNIT_CANON.get(unit)
    if canon is None:
        return None
    canon_unit, factor = canon
    try:
        amount = Decimal(number) * factor
    except InvalidOperation:
        return None
    if amount <= 0:
        return None
    return f"{_format_amount(amount)}{canon_unit}"


def extract_dosage_tokens(text: str) -> set[str]:
    """Extract normalised strength/spec tokens.

    Units are canonicalised (g/gm -> mg, l -> ml) so "1g" and "1000mg" compare equal.
    If no explicit unit is present but the line names a dose form (TAB, INJ, ...), bare
    numbers are read as milligrams: "TAB AUGMNTN 625 DUO (1X10)" -> {"625mg"}.

    >>> sorted(extract_dosage_tokens("Amoxicillin 500mg + Clavulanic Acid 125 mg Tablet"))
    ['125mg', '500mg']
    >>> extract_dosage_tokens("Fully Synthetic Engine Oil 5W-30")
    {'5w30'}
    """
    cleaned = strip_pack_annotations(strip_noise_tokens(text))
    cleaned = _SAE_GRADE_FIX_RE.sub(r"\1W\2", cleaned)

    tokens: set[str] = set()
    for match in _DOSAGE_RE.finditer(cleaned):
        token = _canonical_token(match.group(1), match.group(2))
        if token is not None:
            tokens.add(token)
    if tokens or not _DOSE_FORM_RE.search(cleaned):
        return tokens

    for match in _BARE_NUMBER_RE.finditer(cleaned):
        token = _canonical_token(match.group(1), "mg")
        if token is not None:
            tokens.add(token)
    return tokens


def extract_pack_multiplier(raw: str) -> int:
    """Return the number of base units in one billed pack, or 1 if no pack is stated.

    "1x10" -> 10, "10x10" -> 100, "10's" / "10s" / "strip of 10" / "(10 tabs)" -> 10.
    The result is clamped to [1, 500].
    """
    raw = _cap(raw)
    for pattern in _PACK_PATTERNS:
        match = pattern.search(raw)
        if match is None:
            continue
        product = 1
        for group in match.groups():
            product *= int(group)
        if product < PACK_MULTIPLIER_MIN:
            continue
        return min(product, PACK_MULTIPLIER_MAX)
    return 1


def _group_by_unit(tokens: Iterable[str]) -> dict[str, list[str]]:
    """Group strength tokens by unit. Micrograms join milligrams (500mcg == 0.5mg)."""
    groups: dict[str, list[str]] = defaultdict(list)
    for token in tokens:
        match = _TOKEN_SPLIT_RE.match(token)
        if match is not None and match.group(2) == "mcg":
            groups["mg"].append(_format_amount(Decimal(match.group(1)) / 1000))
        elif match is not None:
            groups[match.group(2)].append(match.group(1))
        elif re.fullmatch(r"\d+w\d{2}", token):
            groups["sae"].append(token)
        else:
            groups[f"other:{token}"].append(token)
    return groups


def dosages_conflict(left: set[str], right: set[str]) -> bool:
    """True when both sides state a strength in the same unit and the strengths differ.

    * Either side empty -> no conflict (absence of evidence is not a conflict).
    * Units stated on only one side are ignored ("100iu" vs "100iu" + "3ml" agree).
    * A combination matches its total: {"625mg"} agrees with {"500mg", "125mg"}.
    """
    if not left or not right or left == right:
        return False
    left_groups, right_groups = _group_by_unit(left), _group_by_unit(right)
    for unit in left_groups.keys() & right_groups.keys():
        a, b = left_groups[unit], right_groups[unit]
        if set(a) == set(b):
            continue
        numeric = unit in {"mg", "ml", "iu", "%"}
        if numeric and {Decimal(x) for x in a} == {Decimal(x) for x in b}:
            continue  # 0.5mg vs 500mcg
        summable = unit in {"mg", "ml", "iu"} and (len(a) == 1 or len(b) == 1)
        if summable and sum(map(Decimal, a)) == sum(map(Decimal, b)):
            continue
        return True
    return False


def normalize_match_key(text: str) -> str:
    """Lower-case key for exact lookups. SQL twin:
    `btrim(regexp_replace(lower(x), MATCH_KEY_SQL_PATTERN, ' ', 'g'))`."""
    return _MATCH_KEY_RE.sub(" ", text.lower()).strip()
