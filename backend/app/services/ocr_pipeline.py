"""Document ingestion: validate, render, and turn bill pages into positioned text blocks.

Two extraction paths, chosen per page:

* **Digital PDF pages** (>= 15 readable words in the text layer): PyMuPDF words are grouped
  into visual lines (vertical centres within 4pt). Exact text, confidence 1.0.
* **Scanned pages and image files**: the page is rasterised, normalised (grayscale, CLAHE
  contrast, projection-profile deskew for tilts under 12 degrees) and read by RapidOCR.

Every block's bounding box is normalised to [0, 1] page coordinates (top-left origin) in the
coordinate frame of the *original* page, so the frontend can overlay it on the rendered page.
OCR boxes found on a deskewed image are mapped back through the inverse rotation.

Bounding-box coordinates are one of the two places floats are allowed (CLAUDE.md). OCR
confidence is a `Decimal` with 4 places, like match confidences.
"""

from __future__ import annotations

import io
import logging
import math
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import cv2
import numpy as np
import pymupdf as fitz
from PIL import Image, ImageOps, UnidentifiedImageError

from app.schemas.contracts import BoundingBox

if TYPE_CHECKING:
    from rapidocr import RapidOCR

logger = logging.getLogger("veritas.ocr")

MAX_PAGES: Final = 15
# Decompression-bomb guard: refuse images above this many pixels (about 8200 x 8200).
MAX_IMAGE_PIXELS: Final = 67_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
# Longest side of any raster we render or OCR. Larger pages are rendered at a lower DPI.
MAX_RASTER_SIDE_PX: Final = 5000
MAX_IMAGE_SIDE_PX: Final = 2800
DIGITAL_MIN_WORDS: Final = 15
LINE_Y_TOLERANCE_PT: Final = 4.0
OCR_DPI: Final = 200
RENDER_DPI: Final = 180
MAX_RENDER_DPI: Final = 400
MAX_OCR_SIDE_PX: Final = 3000
MAX_DESKEW_DEGREES: Final = 12.0
MIN_DESKEW_DEGREES: Final = 0.2
MIN_OCR_CONFIDENCE: Final = Decimal("0.30")
# A gap between two OCR word boxes wider than this fraction of the line's average character
# width is a word break. RapidOCR's line text often drops such spaces on rotated scans.
WORD_GAP_SPACE_RATIO: Final = 0.35
# Inside one recognised word, a letter<->digit join must show a wider blank before it is
# split: codes such as GSTINs ("...CDE1234F1Z5") leave ~0.4 char widths after a flat-sided
# letter, while real spaces measure >= 0.46.
CODE_GAP_SPACE_RATIO: Final = 0.5
# Splitting inside one recognised word box has no recogniser evidence behind it, so it
# needs a blank wider than the 0.35 used between word boxes ("Tota|l" leaves ~0.4 at 150 dpi).
INTRA_WORD_SPACE_RATIO: Final = 0.45

DIGITAL_CONFIDENCE: Final = Decimal("1.0000")
_CONFIDENCE_QUANTUM: Final = Decimal("0.0001")

MIME_PDF: Final = "application/pdf"
MIME_PNG: Final = "image/png"
MIME_JPEG: Final = "image/jpeg"
MIME_WEBP: Final = "image/webp"
SUPPORTED_MIME_TYPES: Final = frozenset({MIME_PDF, MIME_PNG, MIME_JPEG, MIME_WEBP})
MAGIC_SNIFF_BYTES: Final = 16


class DocumentError(ValueError):
    """The file is not a supported, readable bill document. The message is user-facing."""


PASSWORD_PROTECTED_MESSAGE: Final = (
    "This PDF is password-protected. Please remove the password and upload again."
)
NO_TEXT_MESSAGE: Final = "No readable text was detected in this image or PDF."


@dataclass(frozen=True, slots=True)
class OcrTextBlock:
    block_id: int
    page_number: int
    text: str
    bbox: BoundingBox  # original page frame: what the user sees on the rendered page
    confidence: Decimal
    # Position in the *deskewed* frame, normalised. On a tilted scan, blocks of one table row
    # have different `bbox.y` values but the same `row_y`. Used for row grouping and reading
    # order. Digital pages and level scans have row_y == bbox centre.
    row_y: float = -1.0
    row_x: float = -1.0
    # Text-line height in the same deskewed frame. The axis-aligned `bbox` of a tilted line
    # is taller than its glyphs (by width x sin(angle)), so row grouping must not use it.
    row_h: float = -1.0
    # Word positions in the reading frame: (text, x1, x2), normalised. Digital pages carry one
    # span per word; OCR blocks one span for the whole block. Used to align table columns.
    spans: tuple[tuple[str, float, float], ...] = ()

    @property
    def row_centre_y(self) -> float:
        return self.row_y if self.row_y >= 0 else (self.bbox.y1 + self.bbox.y2) / 2

    @property
    def row_height(self) -> float:
        return self.row_h if self.row_h > 0 else self.bbox.height

    @property
    def row_left_x(self) -> float:
        return self.row_x if self.row_x >= 0 else self.bbox.x1


@dataclass(frozen=True, slots=True)
class DocumentInfo:
    mime_type: str
    page_count: int


@dataclass(frozen=True, slots=True)
class _RawBlock:
    text: str
    x1: float
    y1: float
    x2: float
    y2: float
    confidence: Decimal
    row_y: float
    row_x: float
    row_h: float = -1.0
    spans: tuple[tuple[str, float, float], ...] = ()


# --------------------------------------------------------------------------------------
# Format detection and validation
# --------------------------------------------------------------------------------------


def sniff_mime(head: bytes) -> str | None:
    """Identify a supported format from its leading magic bytes, or None."""
    if head.startswith(b"%PDF-"):
        return MIME_PDF
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return MIME_PNG
    if head.startswith(b"\xff\xd8\xff"):
        return MIME_JPEG
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return MIME_WEBP
    return None


def detect_mime(file_path: str | Path) -> str:
    path = Path(file_path)
    try:
        with path.open("rb") as fh:
            head = fh.read(MAGIC_SNIFF_BYTES)
    except OSError as exc:
        raise DocumentError(f"cannot read {path.name}: {exc}") from exc
    mime = sniff_mime(head)
    if mime is None:
        raise DocumentError(
            f"{path.name} is not a supported document: expected PDF, PNG, JPEG or WEBP content"
        )
    return mime


def _open_pdf(path: Path) -> fitz.Document:
    # Opened from memory: a failed open must not leave an OS handle on the file (on
    # Windows that would block the upload route from deleting a rejected file).
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DocumentError(f"cannot read {path.name}: {exc}") from exc
    if not data:
        raise DocumentError("The uploaded file is empty.")
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # fitz.FileDataError and friends
        logger.info("cannot open %s as PDF: %s", path.name, exc)
        raise DocumentError("This PDF is damaged or is not a valid PDF file.") from exc
    try:
        # Owner-password-only PDFs (printing/copy restrictions) open with an empty password.
        if doc.needs_pass and not doc.authenticate(""):
            raise DocumentError(PASSWORD_PROTECTED_MESSAGE)
        if doc.page_count < 1:
            raise DocumentError("This PDF has no pages.")
    except DocumentError:
        doc.close()
        raise
    except Exception as exc:
        doc.close()
        raise DocumentError("This PDF is damaged or is not a valid PDF file.") from exc
    return doc


_IMAGE_UNREADABLE: Final = (
    "This image could not be read. It may be corrupt or in an unsupported format."
)


def _to_rgb(image: Image.Image) -> Image.Image:
    """Any PIL mode -> 8-bit RGB, with transparency composited onto white.

    Converting RGBA straight to RGB keeps the colour of fully transparent pixels (often
    black), which turns dark text on a transparent screenshot into black-on-black.
    """
    mode = image.mode
    if mode in ("I;16", "I;16B", "I;16L", "I;16N", "I", "F"):
        pixels = np.asarray(image, dtype=np.float64)
        finite = pixels[np.isfinite(pixels)]
        lo, hi = (float(finite.min()), float(finite.max())) if finite.size else (0.0, 1.0)
        scale = 255.0 / (hi - lo) if hi > lo else 0.0
        scaled = np.nan_to_num((pixels - lo) * scale, nan=255.0).clip(0, 255).astype(np.uint8)
        image = Image.fromarray(scaled, mode="L")
        mode = "L"
    if mode == "P":
        image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        mode = image.mode
    if mode in ("LA", "La", "RGBa", "PA") or (mode == "L" and "transparency" in image.info):
        image = image.convert("RGBA")
        mode = "RGBA"
    if mode == "RGBA":
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.getchannel("A"))
        return background
    return image if mode == "RGB" else image.convert("RGB")


def _open_image(path: Path, max_side: int | None = None) -> Image.Image:
    """Open, validate and normalise an image: first frame, EXIF orientation, RGB on white.

    `max_side` downscales the longest edge (aspect kept, so normalised coordinates stay exact).
    """
    try:
        with Image.open(path) as probe:
            probe.verify()  # structural check; the probe object is unusable afterwards
        image = Image.open(path)
        if image.width * image.height > MAX_IMAGE_PIXELS:
            image.close()
            raise DocumentError(
                "This image is too large to process. Please upload a smaller scan or photo."
            )
        if getattr(image, "n_frames", 1) > 1:
            image.seek(0)  # multi-frame TIFF/WEBP/APNG: the first frame is the document
        image.load()
        image = ImageOps.exif_transpose(image) or image
        image = _to_rgb(image)
    except DocumentError:
        raise
    except Image.DecompressionBombError as exc:
        raise DocumentError(
            "This image is too large to process. Please upload a smaller scan or photo."
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, TypeError) as exc:
        logger.info("cannot open %s as an image: %s", path.name, exc)
        raise DocumentError(_IMAGE_UNREADABLE) from exc
    if image.width < 1 or image.height < 1:
        raise DocumentError(_IMAGE_UNREADABLE)
    if max_side is not None and max(image.size) > max_side:
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    return image


def inspect_document(file_path: str | Path) -> DocumentInfo:
    """Fully validate a document (magic bytes + parse) and return its type and page count."""
    path = Path(file_path)
    mime = detect_mime(path)
    if mime == MIME_PDF:
        with _open_pdf(path) as doc:
            return DocumentInfo(mime_type=mime, page_count=doc.page_count)
    _open_image(path).close()
    return DocumentInfo(mime_type=mime, page_count=1)


# --------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------


def _page_size_ok(page: fitz.Page) -> bool:
    rect = page.rect
    return (
        math.isfinite(rect.width) and math.isfinite(rect.height)
        and rect.width > 0 and rect.height > 0
    )


def _safe_dpi(page: fitz.Page, dpi: int) -> int:
    """`dpi`, lowered so the longest side of the raster stays within `MAX_RASTER_SIDE_PX`."""
    if not _page_size_ok(page):
        raise DocumentError("This PDF page has no printable area.")
    longest_pt = max(page.rect.width, page.rect.height)
    limit = int(MAX_RASTER_SIDE_PX * 72 / longest_pt)
    return max(18, min(dpi, limit))


def render_page_png(file_path: str | Path, page_number: int, dpi: int = RENDER_DPI) -> bytes:
    """Render one page (1-based) as PNG bytes. Images are EXIF-oriented and re-encoded."""
    if not 36 <= dpi <= MAX_RENDER_DPI:
        raise DocumentError(f"dpi must be within [36, {MAX_RENDER_DPI}]")
    path = Path(file_path)
    mime = detect_mime(path)
    if mime == MIME_PDF:
        with _open_pdf(path) as doc:
            if not 1 <= page_number <= doc.page_count:
                raise DocumentError(
                    f"page {page_number} is out of range (document has {doc.page_count})"
                )
            page = doc[page_number - 1]
            pixmap = page.get_pixmap(dpi=_safe_dpi(page, dpi), alpha=False)
            return pixmap.tobytes("png")
    if page_number != 1:
        raise DocumentError(f"page {page_number} is out of range (image has 1 page)")
    image = _open_image(path, max_side=MAX_RASTER_SIDE_PX)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


# --------------------------------------------------------------------------------------
# Digital PDF text layer
# --------------------------------------------------------------------------------------


def _readable(word: str) -> bool:
    """Skip rule/separator glyphs ("|", "----"), but keep a bare "&": it is part of names
    such as "Wheel Alignment & Balancing"."""
    return word == "&" or any(ch.isalnum() for ch in word)


def _digital_lines(page: fitz.Page) -> list[_RawBlock] | None:
    """Group the page's text-layer words into lines, or None if the page looks scanned."""
    words = [w for w in page.get_text("words") if _readable(str(w[4]))]
    if len(words) < DIGITAL_MIN_WORDS:
        return None

    # Words come in the page's *unrotated* frame, while `page.rect` and every rendered PNG
    # use the rotated (displayed) one. Lines are grouped in the text's own (unrotated)
    # frame, then each box is mapped through `rotation_matrix` into the displayed frame.
    rect = page.rect
    if not _page_size_ok(page):
        return None
    width, height = rect.width, rect.height
    rotation = page.rotation % 360
    unrot_w, unrot_h = (height, width) if rotation in (90, 270) else (width, height)
    to_display = page.rotation_matrix
    ordered = sorted(words, key=lambda w: ((w[1] + w[3]) / 2.0, w[0]))

    lines: list[list[Any]] = []
    centres: list[float] = []
    for word in ordered:
        centre = (word[1] + word[3]) / 2.0
        if lines and abs(centre - centres[-1]) <= LINE_Y_TOLERANCE_PT:
            lines[-1].append(word)
            n = len(lines[-1])
            centres[-1] += (centre - centres[-1]) / n  # running mean keeps long lines stable
        else:
            lines.append([word])
            centres.append(centre)

    blocks: list[_RawBlock] = []
    for line in lines:
        line.sort(key=lambda w: w[0])
        text = " ".join(str(w[4]) for w in line).strip()
        if not text:
            continue
        box = fitz.Rect(
            min(w[0] for w in line), min(w[1] for w in line),
            max(w[2] for w in line), max(w[3] for w in line),
        )
        if rotation:
            box = box * to_display
        coords = (box.x0 / width, box.y0 / height, box.x1 / width, box.y1 / height)
        if not all(math.isfinite(c) for c in coords):
            continue
        blocks.append(
            _RawBlock(
                text=text,
                x1=coords[0],
                y1=coords[1],
                x2=coords[2],
                y2=coords[3],
                confidence=DIGITAL_CONFIDENCE,
                row_y=(sum((w[1] + w[3]) / 2.0 for w in line) / len(line)) / unrot_h,
                row_x=min(w[0] for w in line) / unrot_w,
                spans=tuple(
                    (str(w[4]), w[0] / unrot_w, w[2] / unrot_w) for w in line
                ),
            )
        )
    return blocks


# --------------------------------------------------------------------------------------
# Image preprocessing (OpenCV)
# --------------------------------------------------------------------------------------


def _pixmap_to_bgr(page: fitz.Page, dpi: int) -> np.ndarray:
    pixmap = page.get_pixmap(dpi=_safe_dpi(page, dpi), alpha=False, colorspace=fitz.csRGB)
    rgb = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.h, pixmap.w, pixmap.n)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def _image_to_bgr(path: Path) -> np.ndarray:
    rgb = np.asarray(_open_image(path, max_side=MAX_IMAGE_SIDE_PX))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def _limit_size(image: np.ndarray) -> np.ndarray:
    h, w = image.shape[:2]
    longest = max(h, w)
    if longest <= MAX_OCR_SIDE_PX:
        return image
    scale = MAX_OCR_SIDE_PX / longest
    return cv2.resize(image, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)


def estimate_skew_angle(gray: np.ndarray) -> float:
    """Rotation (degrees, OpenCV sign convention) that best levels the text rows.

    Projection-profile search: text rows give the horizontal ink profile its sharpest peaks
    (highest variance) when level. Coarse 0.5 degree sweep over +/-12, then a 0.1 refinement.
    Ties prefer the smaller rotation, so a level page always returns 0.
    """
    h, w = gray.shape[:2]
    scale = min(1.0, 1000.0 / max(h, w))
    small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    _, ink = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    if cv2.countNonZero(ink) < 0.001 * ink.size:
        return 0.0
    sh, sw = ink.shape[:2]
    centre = (sw / 2.0, sh / 2.0)

    def profile_score(angle: float) -> tuple[float, float]:
        matrix = cv2.getRotationMatrix2D(centre, angle, 1.0)
        rotated = cv2.warpAffine(ink, matrix, (sw, sh), flags=cv2.INTER_NEAREST, borderValue=0)
        rows = rotated.sum(axis=1, dtype=np.float64)
        return float(np.var(rows)), -abs(angle)

    coarse = [round(a, 1) for a in np.arange(-MAX_DESKEW_DEGREES, MAX_DESKEW_DEGREES + 0.01, 0.5)]
    best = max(coarse, key=profile_score)
    fine = [round(best + d, 1) for d in np.arange(-0.5, 0.51, 0.1)]
    fine = [a for a in fine if abs(a) < MAX_DESKEW_DEGREES]
    return max(fine, key=profile_score)


def preprocess_for_ocr(image_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray | None]:
    """Grayscale + CLAHE + deskew. Returns (image for OCR, inverse affine or None)."""
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    gray = clahe.apply(gray)

    angle = estimate_skew_angle(gray)
    inverse: np.ndarray | None = None
    if MIN_DESKEW_DEGREES <= abs(angle) < MAX_DESKEW_DEGREES:
        gray, matrix = rotate_expanded(gray, angle)
        inverse = cv2.invertAffineTransform(matrix)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR), inverse


def rotate_expanded(image: np.ndarray, angle: float) -> tuple[np.ndarray, np.ndarray]:
    """Rotate about the centre onto a canvas grown to the rotated bounding box.

    The canvas is padded with white (`borderValue=(255, 255, 255)`), never black: black
    wedges read as ink to the detector, and a same-size canvas would clip corner text.
    Returns (rotated image, the 2x3 forward affine matrix).
    """
    h, w = image.shape[:2]
    matrix = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
    cos, sin = abs(matrix[0, 0]), abs(matrix[0, 1])
    new_w = math.ceil(h * sin + w * cos)
    new_h = math.ceil(h * cos + w * sin)
    matrix[0, 2] += new_w / 2.0 - w / 2.0
    matrix[1, 2] += new_h / 2.0 - h / 2.0
    rotated = cv2.warpAffine(
        image, matrix, (new_w, new_h), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255),
    )
    return rotated, matrix


# --------------------------------------------------------------------------------------
# Word re-spacing
# --------------------------------------------------------------------------------------
#
# RapidOCR's recogniser often drops the space between two words on rotated scans
# ("INV-2026-0042Ref", "CITYCAREMULTISPECIALITY"). Its own word/character boxes are
# estimates from CTC decoding frames, too coarse to tell a space from letter spacing, so
# gaps are measured on the deskewed pixels instead: a run of blank columns wider than
# `WORD_GAP_SPACE_RATIO` x the line's average character width is a word break. Spaces are
# only ever added, never removed, and never inside numbers or codes.

_NARROW_CHARS: Final = frozenset("iIl1!|.,:;'`()[]{}fjrt-/")
_WIDE_CHARS: Final = frozenset("mwMW@%")
_NO_SPACE_BEFORE: Final = frozenset(".,:;!?%)]}-/")
_NO_SPACE_AFTER: Final = frozenset("([{-/")
# A label running straight into a currency prefix, after a lowercase letter ("TotalRs.",
# "SubtotalINR", "AmountUSD", "Total₹") or after its colon ("Total:Rs.", "Amount:INR").
# Split with no gap evidence: JPEG blur often closes that gap and merges the boxes. The
# prefix must end the token or meet "." / a digit, so words that merely contain these
# letters ("Hrs", "INRush", "USDA") are left alone.
_CURRENCY_LABEL_JOIN: Final = re.compile(
    r"(?<=[a-z:])(?=(?:Rs|INR|USD|EUR|GBP|AED)(?![A-Za-z])|[₹$€£])"
)


def _glyph_weight(char: str) -> float:
    """Rough relative advance width, to place a break inside a word box."""
    if char in _NARROW_CHARS:
        return 0.55
    if char in _WIDE_CHARS:
        return 1.45
    return 1.25 if char.isupper() else 1.0


def _is_token_boundary(left: str, right: str) -> bool:
    """camelCase (`aB`) or digit-to-letter (`2R`) transition."""
    return (left.islower() and right.isupper()) or (left.isdigit() and right.isalpha())


def _may_break(before: str, left: str, right: str) -> bool:
    """Whether a space may go between `left` and `right` (`before` precedes `left`)."""
    if left.isdigit() and right.isdigit():
        return False  # never split a number ("11430.60", "560001")
    if left in ".," and before.isdigit() and right.isdigit():
        return False  # decimal / thousands separator inside a number
    return right not in _NO_SPACE_BEFORE and left not in _NO_SPACE_AFTER


def _widest_blank(runs: Sequence[tuple[float, float]], lo: float, hi: float) -> float:
    """Widest blank-column run within [lo, hi]."""
    return max((min(end, hi) - max(start, lo) for start, end in runs), default=0.0)


def respace_line(
    text: str,
    words: Sequence[tuple[str, float, float]],
    blank_runs: Sequence[tuple[float, float]],
    avg_char_width: float,
) -> str:
    """Re-insert the word breaks the recogniser dropped from one OCR line.

    `words` are RapidOCR word boxes as (text, left x, right x) and `blank_runs` the
    ink-free column runs (start x, end x) of the same line, all in the deskewed frame.
    Between two words a space is added when the recogniser printed none and the blank run
    between them exceeds `WORD_GAP_SPACE_RATIO * avg_char_width`, or when their boxes do not
    overlap and the join is a camelCase / digit-to-letter transition. Inside a word box a
    blank run that wide also splits it; this part is skipped when the words do not carry
    exactly the characters of `text`. Last, a label running into a currency prefix after a
    lowercase letter or a colon (`TotalRs.`, `SubtotalINR`, `Total:Rs.`) is split regardless
    of gaps or box overlap.
    """
    spaced = _respace_by_gaps(text, words, blank_runs, avg_char_width)
    return _CURRENCY_LABEL_JOIN.sub(" ", spaced)


def _respace_by_gaps(
    text: str,
    words: Sequence[tuple[str, float, float]],
    blank_runs: Sequence[tuple[float, float]],
    avg_char_width: float,
) -> str:
    """Gap- and transition-based half of `respace_line`."""
    words = [(w.strip(), left, right) for w, left, right in words if w.strip()]
    if not words or avg_char_width <= 0 or "".join(w for w, _, _ in words) != "".join(text.split()):
        return text
    threshold = WORD_GAP_SPACE_RATIO * avg_char_width
    margin = 0.25 * avg_char_width

    # Where the recogniser itself put a space between consecutive words.
    spaced: list[bool] = []
    cursor = 0
    for word, _, _ in words:
        index = text.index(word[0], cursor)
        spaced.append(index > 0 and text[index - 1].isspace())
        cursor = index + len(word)

    pieces: list[str] = []
    for position, (word, left, right) in enumerate(words):
        if position > 0:
            previous, _, previous_right = words[position - 1]
            before = previous[-2] if len(previous) > 1 else ""
            gap = _widest_blank(blank_runs, previous_right - margin * 2, left + margin * 2)
            separate = left - previous_right >= 0
            if spaced[position] or (
                _may_break(before, previous[-1], word[0])
                and (gap > threshold or (separate and _is_token_boundary(previous[-1], word[0])))
            ):
                pieces.append(" ")
        pieces.append(_split_word_on_blanks(word, left, right, blank_runs, avg_char_width))
    return "".join(pieces)


def _split_word_on_blanks(
    word: str,
    left: float,
    right: float,
    blank_runs: Sequence[tuple[float, float]],
    avg_char_width: float,
) -> str:
    """Split one word box at blank runs wider than `INTRA_WORD_SPACE_RATIO` inside it.

    Character positions inside a box are estimates, so a blank is matched to the nearest
    character boundary within 0.75 char widths, preferring a boundary right after
    punctuation (`Rs.|11`, `Date:|15`, `you.|Get`). Letter<->digit joins need a blank wider
    than `CODE_GAP_SPACE_RATIO` so alphanumeric codes are never cut.
    """
    if len(word) < 2 or right <= left:
        return word
    threshold = INTRA_WORD_SPACE_RATIO * avg_char_width
    margin = 0.25 * avg_char_width
    snap = 0.75 * avg_char_width
    weights = [_glyph_weight(char) for char in word]
    scale = (right - left) / sum(weights)
    edges = [left]
    for weight in weights:
        edges.append(edges[-1] + weight * scale)
    breaks: set[int] = set()
    for start, end in blank_runs:
        if end - start <= threshold or start < left + margin or end > right - margin:
            continue
        centre = (start + end) / 2
        candidates = [i for i in range(1, len(word)) if abs(edges[i] - centre) <= snap]
        if not candidates:
            continue
        after_punct = [
            i for i in candidates
            if word[i - 1] in ".,:;" and word[i].isalnum()
            and _may_break(word[i - 2] if i >= 2 else "", word[i - 1], word[i])
        ]
        k = min(after_punct or candidates, key=lambda i: abs(edges[i] - centre))
        before, a, b = (word[k - 2] if k >= 2 else ""), word[k - 1], word[k]
        code_join = (a.isalpha() and b.isdigit()) or (a.isdigit() and b.isalpha())
        if _may_break(before, a, b) and (
            not code_join or end - start > CODE_GAP_SPACE_RATIO * avg_char_width
        ):
            breaks.add(k)
    return "".join((" " + char) if i in breaks else char for i, char in enumerate(word))


def _line_blank_runs(
    gray: np.ndarray, polygon: np.ndarray
) -> tuple[list[tuple[float, float]], float]:
    """Ink-free column runs (absolute x) of one detected line, and its average char pitch."""
    xs, ys = polygon[:, 0], polygon[:, 1]
    x1, x2 = max(0, int(xs.min())), min(gray.shape[1], math.ceil(xs.max()))
    y1, y2 = max(0, int(ys.min())), min(gray.shape[0], math.ceil(ys.max()))
    # Trim only a sliver (neighbouring lines' stray descenders): trimming more cuts the bars
    # off T / L / f and leaves fake word gaps beside their stems ("T otal", "MUL T I").
    trim = (y2 - y1) // 12
    crop = gray[y1 + trim : y2 - trim, x1:x2]
    if crop.size == 0 or crop.shape[0] < 4 or crop.shape[1] < 4:
        return [], 0.0
    _, ink = cv2.threshold(crop, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    blank = ink.sum(axis=0) <= 1  # one stray pixel (JPEG noise) still counts as blank
    inked = np.flatnonzero(~blank)
    if inked.size == 0:
        return [], 0.0
    runs: list[tuple[float, float]] = []
    start: int | None = None
    for column in range(int(inked[0]), int(inked[-1]) + 1):
        if blank[column] and start is None:
            start = column
        elif not blank[column] and start is not None:
            runs.append((float(x1 + start), float(x1 + column)))
            start = None
    return runs, float(inked[-1] - inked[0] + 1)


def _respace_ocr_line(
    text: str, word_boxes: Sequence[Sequence[Any]] | None, gray: np.ndarray, polygon: np.ndarray
) -> str:
    """Apply `respace_line` to one RapidOCR result; keep `text` on any inconsistency."""
    if not word_boxes:
        return text
    words: list[tuple[str, float, float]] = []
    for item in word_boxes:
        try:
            xs = np.asarray(item[2], dtype=np.float64).reshape(-1, 2)[:, 0]
            words.append((str(item[0]), float(xs.min()), float(xs.max())))
        except (IndexError, TypeError, ValueError):
            return text
    runs, ink_width = _line_blank_runs(gray, polygon)
    char_count = len("".join(text.split()))
    if ink_width <= 0 or char_count == 0:
        return text
    return respace_line(text, words, runs, ink_width / char_count)


# --------------------------------------------------------------------------------------
# RapidOCR (lazy, thread-safe singleton)
# --------------------------------------------------------------------------------------

_ocr_engine: RapidOCR | None = None
_ocr_init_lock = threading.Lock()
_ocr_run_lock = threading.Lock()


def get_ocr_engine() -> RapidOCR:
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_init_lock:
            if _ocr_engine is None:
                from rapidocr import RapidOCR  # heavy import, deferred on purpose

                logging.getLogger("RapidOCR").setLevel(logging.WARNING)
                _ocr_engine = RapidOCR()
    return _ocr_engine


def _confidence(score: object) -> Decimal | None:
    """OCR score as a 4-place Decimal in [0, 1]; None when it is missing or not finite."""
    try:
        value = Decimal(str(score))
    except (ArithmeticError, ValueError, TypeError):
        return None
    if not value.is_finite():
        return None
    value = value.quantize(_CONFIDENCE_QUANTUM, rounding=ROUND_HALF_UP)
    return min(Decimal("1"), max(Decimal("0"), value))


def _ocr_blocks(image_bgr: np.ndarray) -> list[_RawBlock]:
    image_bgr = _limit_size(image_bgr)
    height, width = image_bgr.shape[:2]
    prepared, inverse = preprocess_for_ocr(image_bgr)
    frame_h, frame_w = prepared.shape[:2]  # deskewed frame (larger when rotated)
    gray = cv2.cvtColor(prepared, cv2.COLOR_BGR2GRAY)

    engine = get_ocr_engine()
    try:
        with _ocr_run_lock:
            output = engine(prepared, return_word_box=True)
    except Exception:  # a recogniser crash on one page must not kill the whole document
        logger.exception("OCR engine failed on a %dx%d image", frame_w, frame_h)
        return []
    if output is None:
        return []
    boxes = getattr(output, "boxes", None)
    texts: Sequence[str] = getattr(output, "txts", None) or ()
    scores: Sequence[object] = getattr(output, "scores", None) or ()
    word_results: Sequence[Any] = getattr(output, "word_results", None) or ()
    if boxes is None or len(texts) == 0 or len(boxes) == 0:
        return []

    blocks: list[_RawBlock] = []
    for index, (polygon, text, score) in enumerate(zip(boxes, texts, scores, strict=False)):
        text = str(text or "").strip()
        confidence = _confidence(score)
        if not text or confidence is None or confidence < MIN_OCR_CONFIDENCE:
            continue
        try:
            points = np.asarray(polygon, dtype=np.float64).reshape(-1, 2)
        except (TypeError, ValueError):
            continue
        if points.shape[0] < 2 or not np.isfinite(points).all():
            continue
        text = _respace_ocr_line(
            text, word_results[index] if index < len(word_results) else None, gray, points
        )
        row_y = float(points[:, 1].mean()) / frame_h  # deskewed frame
        row_x = float(points[:, 0].min()) / frame_w
        row_x2 = float(points[:, 0].max()) / frame_w
        row_h = float(points[:, 1].max() - points[:, 1].min()) / frame_h
        if inverse is not None:
            points = cv2.transform(points.reshape(-1, 1, 2), inverse).reshape(-1, 2)
        xs, ys = points[:, 0], points[:, 1]
        blocks.append(
            _RawBlock(
                text=text,
                x1=float(xs.min()) / width,
                y1=float(ys.min()) / height,
                x2=float(xs.max()) / width,
                y2=float(ys.max()) / height,
                confidence=confidence,
                row_y=row_y,
                row_x=row_x,
                row_h=row_h,
                spans=((text, row_x, row_x2),),
            )
        )
    return blocks


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------


def _clamp(value: float) -> float:
    return min(1.0, max(0.0, value))


def _finalise(page_number: int, raw: list[_RawBlock], next_id: int) -> list[OcrTextBlock]:
    ordered = sorted(raw, key=lambda b: (round(b.row_y, 4), round(b.row_x, 4)))
    blocks: list[OcrTextBlock] = []
    for offset, block in enumerate(ordered):
        bbox = BoundingBox(
            x1=_clamp(block.x1), y1=_clamp(block.y1), x2=_clamp(block.x2), y2=_clamp(block.y2)
        )
        blocks.append(
            OcrTextBlock(
                block_id=next_id + offset,
                page_number=page_number,
                text=block.text,
                bbox=bbox,
                confidence=block.confidence,
                row_y=_clamp(block.row_y),
                row_x=_clamp(block.row_x),
                row_h=_clamp(block.row_h) if block.row_h > 0 else -1.0,
                spans=tuple((t, _clamp(a), _clamp(b)) for t, a, b in block.spans),
            )
        )
    return blocks


def extract_document_blocks(file_path: str | Path) -> tuple[int, list[OcrTextBlock]]:
    """Return (total_pages, blocks). Only the first `MAX_PAGES` pages are read.

    Block ids are unique across the document and follow reading order (page, top, left).
    CPU-bound and blocking: call it through `asyncio.to_thread` from async code.
    """
    path = Path(file_path)
    mime = detect_mime(path)
    blocks: list[OcrTextBlock] = []

    if mime == MIME_PDF:
        with _open_pdf(path) as doc:
            total_pages = doc.page_count
            for index in range(min(total_pages, MAX_PAGES)):
                page = doc[index]
                if not _page_size_ok(page):
                    logger.warning(
                        "%s page %d has no printable area; skipped", path.name, index + 1
                    )
                    continue
                raw = _digital_lines(page)
                if raw is None:  # scanned (or mixed) page: rasterise and OCR this page only
                    raw = _ocr_blocks(_pixmap_to_bgr(page, OCR_DPI))
                blocks.extend(_finalise(index + 1, raw, len(blocks) + 1))
        if total_pages > MAX_PAGES:
            logger.warning("%s has %d pages; only the first %d were read",
                           path.name, total_pages, MAX_PAGES)
        return total_pages, blocks

    raw = _ocr_blocks(_image_to_bgr(path))
    return 1, _finalise(1, raw, 1)
