"""Billing-dispute dossier: a formal refund-demand notice built from a completed audit.

`build_dispute_letter` is deterministic: the same `AuditReportResponse` always gives the same
letter. Every amount in it is copied from the report (line verdicts, findings, totals) and
formatted with `Decimal`; nothing is recomputed or judged here. The per-line explanations are
the rule engine's own text, and the citations are the regulatory sources recorded against
each finding.

Optional prose polish (`build_dispute_letter_polished`): when the caller asks for it and
`ANTHROPIC_API_KEY` is set, Claude may reword the executive-summary paragraph only. The
reworded paragraph is accepted only if it carries exactly the same numbers as the
deterministic one (same numeric tokens, same counts); otherwise the deterministic paragraph is
kept. Claude never sees or edits the itemised table, the totals or the demand.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Literal, Protocol

from app.core.config import settings
from app.models.forensics import RuleCode
from app.schemas.contracts import (
    AuditReportResponse,
    LineAuditVerdict,
    ResolvedLineItem,
    RuleFindingOut,
    sanitize_text,
)

logger = logging.getLogger("veritas.dispute")

MONEY: Final = Decimal("0.01")
ZERO: Final = Decimal("0.00")
HUNDRED: Final = Decimal("100")
POLISH_MAX_TOKENS: Final = 700
POLISH_TIMEOUT_S: Final = 30.0

SummarySource = Literal["deterministic", "claude"]

RULE_TITLES: Final[dict[str, str]] = {
    RuleCode.PRICE_CEILING_EXCEEDED.value: "Price above regulated ceiling",
    RuleCode.TAX_SLAB_VIOLATION.value: "GST above statutory slab",
    RuleCode.UNBUNDLED_CONSUMABLE.value: "Unbundled consumable",
    RuleCode.DUPLICATE_CHARGE.value: "Duplicate charge",
    RuleCode.DURATION_ANOMALY.value: "Bed-days beyond admission",
    RuleCode.ARITHMETIC_MISMATCH.value: "Line arithmetic overstated",
    RuleCode.GRAND_TOTAL_MISMATCH.value: "Grand total padded",
}

# (singular, plural) phrases for the executive summary.
RULE_PHRASES: Final[dict[str, tuple[str, str]]] = {
    RuleCode.PRICE_CEILING_EXCEEDED.value: (
        "price above its regulated ceiling",
        "prices above their regulated ceilings",
    ),
    RuleCode.TAX_SLAB_VIOLATION.value: (
        "GST charge above the statutory slab",
        "GST charges above the statutory slab",
    ),
    RuleCode.UNBUNDLED_CONSUMABLE.value: (
        "routine consumable billed separately",
        "routine consumables billed separately",
    ),
    RuleCode.DUPLICATE_CHARGE.value: ("duplicate charge", "duplicate charges"),
    RuleCode.DURATION_ANOMALY.value: (
        "bed-day charge beyond the admission period",
        "bed-day charges beyond the admission period",
    ),
    RuleCode.ARITHMETIC_MISMATCH.value: (
        "line total overstated against its own arithmetic",
        "line totals overstated against their own arithmetic",
    ),
    RuleCode.GRAND_TOTAL_MISMATCH.value: (
        "grand total padded above the sum of its lines",
        "grand totals padded above the sum of their lines",
    ),
}

REGULATORY_LABELS: Final[dict[str, str]] = {
    "NPPA_DPCO_2025": "NPPA DPCO: Drugs (Prices Control) Order ceiling-price schedule (2025)",
    "NPPA_MEDICAL_DEVICE_2025": "NPPA medical-device ceiling-price schedule (2025)",
    "CGHS_RATE_2025": "CGHS Rate Schedule (2025)",
    "OEM_STANDARD_RATE_2025": "OEM Standard Rate schedule (2025)",
}

_CURRENCY_SYMBOLS: Final = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}
_MONTHS: Final = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_NUMBER_TOKEN_RE: Final = re.compile(r"\d+(?:[.,]\d+)*")
_WHITESPACE_RE: Final = re.compile(r"\s+")


# --------------------------------------------------------------------------------------
# Formatting (pure, Decimal only)
# --------------------------------------------------------------------------------------


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


def _group(whole: str, indian: bool) -> str:
    if len(whole) <= 3:
        return whole
    if not indian:
        return f"{int(whole):,}"
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail])


def format_money(amount: Decimal, currency: str = "INR") -> str:
    """`Decimal("1234567.5"), "INR"` -> `"₹12,34,567.50"` (lakh grouping for INR)."""
    code = currency.upper()
    quantized = _money(amount)
    whole, fraction = f"{abs(quantized):.2f}".split(".")
    symbol = _CURRENCY_SYMBOLS.get(code, f"{code} ")
    sign = "-" if quantized < 0 else ""
    return f"{sign}{symbol}{_group(whole, code == 'INR')}.{fraction}"


def format_date(value: date | datetime | None) -> str:
    if value is None:
        return "(date not stated)"
    day = value.date() if isinstance(value, datetime) else value
    return f"{day.day:02d} {_MONTHS[day.month - 1]} {day.year}"


def humanize_rule(code: str) -> str:
    return RULE_TITLES.get(code, code.replace("_", " ").capitalize())


def humanize_citation(citation: str) -> str:
    """`"NPPA_DPCO_2025 | SKU PH-PANTO-40-INJ"` -> the schedule's full name plus the SKU."""
    parts = [part.strip() for part in citation.split("|")]
    if parts and parts[0] in REGULATORY_LABELS:
        parts[0] = REGULATORY_LABELS[parts[0]]
    return ", ".join(part for part in parts if part)


def _inline(text: str | None, fallback: str = "") -> str:
    """One line of plain text: control characters and line breaks become spaces."""
    return sanitize_text(text, 500) or fallback


def _cell(text: str | None) -> str:
    """Text safe inside a Markdown table cell: one line, pipes escaped."""
    return _inline(text).replace("|", "\\|")


def _markdown_table(header: Sequence[str], rows: Sequence[Sequence[str]], right: set[int]) -> str:
    """A pipe table padded to equal column widths, so it also reads well as plain text."""
    table = [list(header), *[list(row) for row in rows]]
    widths = [max(len(row[i]) for row in table) for i in range(len(header))]
    widths = [max(width, 3) for width in widths]

    def line(cells: Sequence[str]) -> str:
        padded = [
            cell.rjust(widths[i]) if i in right else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        ]
        return "| " + " | ".join(padded) + " |"

    divider = "| " + " | ".join(
        ("-" * (widths[i] - 1) + ":") if i in right else "-" * widths[i]
        for i in range(len(header))
    ) + " |"
    return "\n".join([line(table[0]), divider, *(line(row) for row in table[1:])])


# --------------------------------------------------------------------------------------
# Letter model
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DisputedLine:
    verdict: LineAuditVerdict
    item: ResolvedLineItem | None
    findings: tuple[RuleFindingOut, ...]


def _disputed_lines(report: AuditReportResponse) -> list[_DisputedLine]:
    items = {(i.page_number, i.line_number): i for i in report.line_items}
    by_line: dict[tuple[int, int], list[RuleFindingOut]] = {}
    for finding in report.findings:
        if finding.line_number is not None:
            key = (finding.page_number or 1, finding.line_number)
            by_line.setdefault(key, []).append(finding)
    lines = [
        _DisputedLine(
            verdict=verdict,
            item=items.get((verdict.page_number, verdict.line_number)),
            findings=tuple(by_line.get((verdict.page_number, verdict.line_number), [])),
        )
        for verdict in report.line_verdicts
        if verdict.overcharge_delta > ZERO
    ]
    return sorted(lines, key=lambda d: (d.verdict.page_number, d.verdict.line_number))


def _document_findings(report: AuditReportResponse) -> list[RuleFindingOut]:
    return [f for f in report.findings if f.line_number is None and f.overcharge_delta > ZERO]


def total_disputed(report: AuditReportResponse) -> Decimal:
    """The audit's canonical overcharge: line verdict deltas plus document-level padding."""
    if report.total_overcharge is not None:
        return _money(report.total_overcharge)
    lines = sum((d.verdict.overcharge_delta for d in _disputed_lines(report)), ZERO)
    padding = sum((f.overcharge_delta for f in _document_findings(report)), ZERO)
    return _money(lines + padding)


def _citations(report: AuditReportResponse) -> list[str]:
    ordered: list[str] = []
    for finding in _ordered_findings(report):
        if finding.citation:
            label = humanize_citation(finding.citation)
            if label not in ordered:
                ordered.append(label)
    return ordered


def _ordered_findings(report: AuditReportResponse) -> list[RuleFindingOut]:
    def key(finding: RuleFindingOut) -> tuple[int, int, int, str]:
        if finding.line_number is None:
            return (1, 0, 0, finding.rule_code.value)
        return (0, finding.page_number or 1, finding.line_number, finding.rule_code.value)

    return sorted(report.findings, key=key)


def _subject(report: AuditReportResponse, disputed: Decimal) -> str:
    invoice = _inline(report.invoice_number, "(number not stated)")
    dated = format_date(report.invoice_date)
    if disputed > ZERO:
        return (
            f"Dispute of invoice {invoice} dated {dated}: refund of "
            f"{format_money(disputed, report.currency)} demanded"
        )
    return f"Request for confirmation of invoice {invoice} dated {dated}"


def executive_summary(report: AuditReportResponse) -> str:
    """The deterministic summary paragraph (the only part the optional polish may reword)."""
    currency = report.currency
    vendor = _inline(report.vendor_name, "the billing provider")
    invoice = _inline(report.invoice_number, "(number not stated)")
    dated = format_date(report.invoice_date)
    billed = report.total_billed or ZERO
    fair = report.total_verified_fair or ZERO
    disputed = total_disputed(report)

    if disputed <= ZERO:
        return (
            f"An itemised audit of invoice {invoice} dated {dated}, issued by {vendor}, found no "
            f"charge above its verified fair value. All {format_money(billed, currency)} billed "
            f"is supported by the applicable rate schedules, and no amount is disputed."
        )

    counts = Counter(f.rule_code.value for f in report.findings if f.overcharge_delta > ZERO)
    parts: list[str] = []
    for code in RULE_TITLES:
        n = counts.get(code, 0)
        if n:
            singular, plural = RULE_PHRASES[code]
            parts.append(f"{n} {singular if n == 1 else plural}")
    if len(parts) > 1:
        breakdown = ", ".join(parts[:-1]) + " and " + parts[-1]
    else:
        breakdown = parts[0] if parts else "charges above verified fair value"

    share = ""
    if billed > ZERO:
        pct = (disputed / billed * HUNDRED).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        share = f" ({pct}% of the bill)"
    lines = len(_disputed_lines(report))
    line_word = "line item" if lines == 1 else "line items"
    return (
        f"An itemised audit of invoice {invoice} dated {dated}, issued by {vendor}, found that "
        f"{format_money(disputed, currency)} of the {format_money(billed, currency)} billed"
        f"{share} is not supported by the applicable rate schedules or by the invoice's own "
        f"arithmetic. {lines} {line_word} are affected, through {breakdown}. The verified fair "
        f"value of the goods and services supplied is {format_money(fair, currency)}. I "
        f"therefore dispute {format_money(disputed, currency)} and request a corrected invoice "
        f"and a refund of the excess."
    )


# --------------------------------------------------------------------------------------
# Builder
# --------------------------------------------------------------------------------------


def _discrepancy_table(report: AuditReportResponse, disputed: Decimal) -> str:
    currency = report.currency
    if disputed <= ZERO:
        return (
            "No disputed overcharges. Every billed line is supported by the applicable rate "
            "schedules and by the invoice's own arithmetic."
        )
    rows: list[list[str]] = []
    for index, line in enumerate(_disputed_lines(report), start=1):
        verdict = line.verdict
        position = f"L{verdict.line_number}"
        if verdict.page_number > 1:
            position += f" p{verdict.page_number}"
        description = line.item.raw_description if line.item else "(line not found)"
        codes = verdict.rule_codes or [f.rule_code.value for f in line.findings]
        rows.append(
            [
                str(index),
                position,
                _cell(description),
                _cell(" + ".join(humanize_rule(code) for code in codes)),
                format_money(verdict.billed_line_total, currency),
                format_money(verdict.fair_line_total, currency),
                format_money(verdict.overcharge_delta, currency),
            ]
        )
    for finding in _document_findings(report):
        rows.append(
            [
                str(len(rows) + 1),
                "Total",
                "Grand total as stated",
                _cell(humanize_rule(finding.rule_code.value)),
                format_money(finding.billed_amount, currency),
                format_money(finding.fair_amount, currency),
                format_money(finding.overcharge_delta, currency),
            ]
        )
    total = f"**{format_money(disputed, currency)}**"
    rows.append(["", "", "**Total disputed**", "", "", "", total])
    header = ["#", "Line", "Item as billed", "Finding", "Billed", "Verified fair", "Overcharge"]
    return _markdown_table(header, rows, right={4, 5, 6})


def _basis_section(report: AuditReportResponse) -> str:
    items = {(i.page_number, i.line_number): i for i in report.line_items}
    blocks: list[str] = []
    for finding in _ordered_findings(report):
        if finding.overcharge_delta <= ZERO:
            continue
        if finding.line_number is None:
            heading = f"**Grand total** · {humanize_rule(finding.rule_code.value)}"
        else:
            item = items.get((finding.page_number or 1, finding.line_number))
            name = item.raw_description if item else f"Line {finding.line_number}"
            heading = (
                f"**Line {finding.line_number} · {_cell(name)}** · "
                f"{humanize_rule(finding.rule_code.value)}"
            )
        text = [heading, finding.explanation.strip()]
        if finding.citation:
            text.append(f"Reference: {humanize_citation(finding.citation)}.")
        blocks.append("  \n".join(text))
    return "\n\n".join(blocks) if blocks else "No discrepancies were identified."


def _letter_markdown(report: AuditReportResponse, subject: str, summary: str) -> str:
    currency = report.currency
    disputed = total_disputed(report)
    vendor = _inline(report.vendor_name, "the billing provider")
    citations = _citations(report)
    audit_done = format_date(report.updated_at or report.created_at)

    facts = _markdown_table(
        ["Field", "Detail"],
        [
            ["To", f"Billing & Accounts Department, {_cell(vendor)}"],
            ["Invoice", f"{_cell(_inline(report.invoice_number, '(number not stated)'))} dated "
                        f"{format_date(report.invoice_date)}"],
            ["Amount billed", format_money(report.total_billed or ZERO, currency)],
            ["Verified fair value", format_money(report.total_verified_fair or ZERO, currency)],
            ["Amount disputed", format_money(disputed, currency)],
            ["Audit reference", f"Veritas Bill case {str(report.job_id)[:8].upper()}, "
                                f"completed {audit_done}"],
        ],
        right=set(),
    )
    references = (
        "\n".join(f"{i}. {label}" for i, label in enumerate(citations, start=1))
        if citations
        else "No external schedule was needed for this audit."
    )
    if disputed > ZERO:
        demand = (
            "Within fifteen (15) days of receiving this notice, please:\n\n"
            "1. issue a corrected invoice that removes or reduces each charge listed in "
            "section 2;\n"
            f"2. refund {format_money(disputed, currency)} to the original mode of payment, or "
            "adjust it against any balance outstanding; and\n"
            "3. explain in writing any item you do not accept, citing the rate schedule or "
            "record you rely on.\n\n"
            "If this is not resolved within that period, I reserve the right to take the matter "
            "to the appropriate consumer forum, ombudsman or insurer without further notice."
        )
    else:
        demand = (
            "Please confirm in writing that the invoice is final and that no further "
            "amount is due."
        )

    title = (
        "# Notice of Billing Dispute and Demand for Refund"
        if disputed > ZERO
        else "# Billing Audit Confirmation — Verified, No Disputed Overcharges"
    )
    return "\n".join(
        [
            title,
            "",
            facts,
            "",
            f"**Subject:** {subject}",
            "",
            "Dear Sir or Madam,",
            "",
            "## 1. Summary",
            "",
            summary,
            "",
            "## 2. Itemised discrepancies",
            "",
            _discrepancy_table(report, disputed),
            "",
            "Amounts are per line as billed. Where several findings touch the same line, the "
            "overcharge is counted once, against a single recomputed fair value.",
            "",
            "## 3. Basis for each discrepancy",
            "",
            _basis_section(report),
            "",
            "## 4. Regulatory and contractual references",
            "",
            references,
            "",
            "Reference values are those recorded against each item in the schedule cited. All "
            "amounts were computed deterministically from the invoice as billed.",
            "",
            "## 5. Demand",
            "",
            demand,
            "",
            "Sincerely,",
            "",
            "Name: ______________________",
            "",
            "Contact: ______________________",
            "",
            "Date: ______________________",
            "",
        ]
    )


def build_dispute_letter(
    report: AuditReportResponse, *, summary: str | None = None
) -> dict[str, Any]:
    """Build the dispute notice. Returns subject, letter_markdown, total_disputed, citations.

    `summary` replaces the executive-summary paragraph (used by the verified polish path).
    """
    disputed = total_disputed(report)
    subject = _subject(report, disputed)
    paragraph = summary if summary is not None else executive_summary(report)
    return {
        "subject": subject,
        "letter_markdown": _letter_markdown(report, subject, paragraph),
        "total_disputed": disputed,
        "citations": _citations(report),
    }


# --------------------------------------------------------------------------------------
# Optional, verified prose polish
# --------------------------------------------------------------------------------------

POLISH_SYSTEM_PROMPT: Final = """\
You copy-edit one paragraph of a formal consumer billing-dispute letter.
Improve its tone and flow for a formal, firm, courteous register. Rules:
- Keep every number, amount, percentage, date, invoice number and name exactly as written.
- Do not add, remove, round or recalculate any figure. Do not add facts or claims.
- Keep the first person ("I").
- Return only the rewritten paragraph as plain text: no heading, no quotes, no markdown.\
"""


class _MessagesAPI(Protocol):
    async def create(self, **kwargs: Any) -> Any: ...


class PolishClient(Protocol):
    @property
    def messages(self) -> _MessagesAPI: ...


def numbers_preserved(original: str, rewritten: str) -> bool:
    """True when both texts carry exactly the same multiset of numeric tokens."""
    return Counter(_NUMBER_TOKEN_RE.findall(original)) == Counter(
        _NUMBER_TOKEN_RE.findall(rewritten)
    )


def _accept_polish(original: str, candidate: str) -> str | None:
    text = _WHITESPACE_RE.sub(" ", candidate).strip().strip('"').strip()
    if not text or len(text) > 2 * len(original) + 200:
        return None
    if text.startswith("#") or "|" in text:
        return None
    return text if numbers_preserved(original, text) else None


async def polish_summary(summary: str, client: PolishClient) -> str | None:
    """Ask Claude to reword `summary`. None when the reply is unusable or changes a number."""
    message = await client.messages.create(
        model=settings.CLAUDE_MODEL,
        max_tokens=POLISH_MAX_TOKENS,
        system=POLISH_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": f"<paragraph>\n{summary}\n</paragraph>"}],
    )
    if getattr(message, "stop_reason", None) not in ("end_turn", "stop_sequence"):
        return None
    text = "".join(
        getattr(block, "text", "")
        for block in message.content
        if getattr(block, "type", "") == "text"
    )
    accepted = _accept_polish(summary, text)
    if accepted is None:
        logger.info("discarded the polished dispute summary: numbers changed or reply unusable")
    return accepted


async def build_dispute_letter_polished(
    report: AuditReportResponse, client: PolishClient | None = None
) -> tuple[dict[str, Any], SummarySource]:
    """The deterministic letter, with a Claude-polished summary when that is safe.

    Falls back to the deterministic letter when no API key is set (and no client is
    injected), when the API errors, or when the polished paragraph changes any number.
    """
    deterministic = executive_summary(report)
    if client is None and not settings.llm_enabled:
        return build_dispute_letter(report), "deterministic"

    polished: str | None = None
    try:
        if client is not None:
            polished = await polish_summary(deterministic, client)
        else:
            import anthropic

            async with anthropic.AsyncAnthropic(
                api_key=settings.ANTHROPIC_API_KEY, timeout=POLISH_TIMEOUT_S, max_retries=1
            ) as live_client:
                polished = await polish_summary(deterministic, live_client)
    except Exception:
        logger.warning(
            "dispute summary polish failed; using the deterministic summary", exc_info=True
        )
        polished = None

    if polished is None:
        return build_dispute_letter(report), "deterministic"
    return build_dispute_letter(report, summary=polished), "claude"


__all__ = [
    "build_dispute_letter",
    "build_dispute_letter_polished",
    "executive_summary",
    "format_money",
    "humanize_citation",
    "humanize_rule",
    "numbers_preserved",
    "total_disputed",
]
