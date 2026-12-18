"""Step 6 verification: live sample cases, the dispute dossier and the reference RRF lab.

* Offline: each sample bill parses back exactly as specified; the rule engine on its
  ground-truth items raises exactly the planned violations; the dispute letter carries
  the engine's exact Decimal figures; the optional polish is accepted only when every
  number survives.
* Live (`live_db`, PostgreSQL + Redis): the three samples run through the real API and
  worker; the dispute-letter endpoint returns the exact overcharge; the reference
  endpoints search the catalogue and explain resolver matches.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.core.config import settings
from app.data.reference_catalog import REFERENCE_CATALOG
from app.forensics import ForensicsEngine
from app.main import app
from app.models.forensics import JobStatus, MatchMethod, RuleCode
from app.schemas.contracts import (
    AuditReportResponse,
    ReferenceItemOut,
    ResolvedLineItem,
)
from app.services.dispute_generator import (
    build_dispute_letter,
    build_dispute_letter_polished,
    executive_summary,
    format_money,
    numbers_preserved,
)
from app.services.entity_resolver import SINGLE_UNIT_UOMS
from app.services.llm_extractor import extract_deterministic
from app.services.ocr_pipeline import extract_document_blocks
from app.services.sample_generator import (
    SAMPLE_NOTICE,
    SAMPLE_PRESETS,
    BillSpec,
    SamplePreset,
    render_bill_pdf,
    render_scanned_jpeg,
)
from app.services.text_normalizer import extract_pack_multiplier
from app.worker.tasks import process_audit_job
from eval.run_benchmark import (
    align,
    build_corpus,
    descriptions_match,
    expected_rule_keys,
    f1,
    percentile_ms,
    ratio,
)
from tests.test_step4_pipeline import RecordingQueue, _infra_problem, _seed

D = Decimal
P = RuleCode.PRICE_CEILING_EXCEEDED
T = RuleCode.TAX_SLAB_VIOLATION
U = RuleCode.UNBUNDLED_CONSUMABLE
DUP = RuleCode.DUPLICATE_CHARGE
DUR = RuleCode.DURATION_ANOMALY
A = RuleCode.ARITHMETIC_MISMATCH
G = RuleCode.GRAND_TOTAL_MISMATCH

# Planned violations per preset: (rule, 1-based line or None for document level).
EXPECTED_FINDINGS: dict[SamplePreset, list[tuple[RuleCode, int | None]]] = {
    SamplePreset.HOSPITAL: [(P, 1), (P, 2), (U, 5), (DUR, 7), (DUP, 8)],
    SamplePreset.DIAGNOSTIC: [(T, 2), (T, 3), (U, 5), (U, 6), (A, 7)],
    SamplePreset.AUTO: [(P, 1), (DUP, 7), (G, None)],
}
# Exact engine outputs (regression values; every figure is a Decimal from the rules).
EXPECTED_TOTALS: dict[SamplePreset, tuple[str, str, str]] = {
    # (total_billed, total_verified_fair, total_overcharge)
    SamplePreset.HOSPITAL: ("30427.16", "18581.96", "11845.20"),
    SamplePreset.DIAGNOSTIC: ("4431.10", "3650.00", "781.10"),
    SamplePreset.AUTO: ("14088.40", "10183.40", "3905.00"),
}
# Per-line overcharge deltas that the dispute table must show.
EXPECTED_LINE_DELTAS: dict[SamplePreset, dict[int, str]] = {
    SamplePreset.HOSPITAL: {1: "553.20", 2: "162.00", 5: "180.00", 7: "10800.00", 8: "150.00"},
    SamplePreset.DIAGNOSTIC: {2: "450.00", 3: "45.00", 5: "33.60", 6: "52.50", 7: "200.00"},
    SamplePreset.AUTO: {1: "1711.00", 7: "944.00"},
}
EXPECTED_SOURCES: dict[SamplePreset, str] = {
    SamplePreset.HOSPITAL: "NPPA DPCO",
    SamplePreset.DIAGNOSTIC: "CGHS Rate Schedule (2025)",
    SamplePreset.AUTO: "OEM Standard Rate schedule (2025)",
}


# --------------------------------------------------------------------------------------
# Offline builders: catalogue entries -> references -> resolved ground-truth lines
# --------------------------------------------------------------------------------------

CATALOGUE = {entry.sku_code: entry for entry in REFERENCE_CATALOG}


def reference_for(sku: str) -> ReferenceItemOut:
    entry = CATALOGUE[sku]
    return ReferenceItemOut(
        id=uuid.uuid5(uuid.NAMESPACE_DNS, sku),
        sku_code=entry.sku_code,
        canonical_name=entry.canonical_name,
        aliases=list(entry.aliases),
        category=entry.category,
        unit_of_measure=entry.unit_of_measure,
        ceiling_price=entry.ceiling_price,
        expected_tax_rate=entry.expected_tax_rate,
        regulatory_source=entry.regulatory_source,
        is_bundled_item=entry.is_bundled_item,
    )


def ground_truth_items(spec: BillSpec) -> list[ResolvedLineItem]:
    """The spec's lines as the resolver should resolve them (expected SKU, pack ceiling)."""
    items: list[ResolvedLineItem] = []
    for number, line in enumerate(spec.lines, start=1):
        assert line.expected_sku is not None
        reference = reference_for(line.expected_sku)
        ceiling = reference.ceiling_price
        multiplier = extract_pack_multiplier(line.description)
        if reference.unit_of_measure.value in SINGLE_UNIT_UOMS and multiplier > 1:
            ceiling = (ceiling * multiplier).quantize(D("0.01"))
        items.append(
            ResolvedLineItem(
                line_number=number,
                raw_description=line.description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                tax_rate_applied=line.tax_rate,
                tax_amount=line.tax_amount or D("0"),
                line_total=line.line_total,
                matched_reference_id=reference.id,
                match_method=MatchMethod.ALIAS,
                match_confidence="1",
                reference=reference,
                unit_of_measure=reference.unit_of_measure.value,
                effective_ceiling_price=ceiling,
            )
        )
    return items


def offline_report(preset: SamplePreset) -> AuditReportResponse:
    spec = SAMPLE_PRESETS[preset]
    items = ground_truth_items(spec)
    result = ForensicsEngine().audit(items, spec.stated_grand_total, spec.admission_days, "INR")
    stamp = datetime(2026, 12, 15, 9, 30, tzinfo=UTC)
    return AuditReportResponse(
        job_id=uuid.uuid5(uuid.NAMESPACE_URL, f"sample:{preset.value}"),
        status=JobStatus.COMPLETED,
        current_stage="COMPLETED",
        filename=spec.filename,
        file_sha256="0" * 64,
        currency="INR",
        vendor_name=spec.vendor_name,
        invoice_number=spec.invoice_number,
        invoice_date=spec.invoice_date,
        admission_days=spec.admission_days,
        stated_grand_total=spec.stated_grand_total,
        total_billed=result.total_billed,
        total_verified_fair=result.total_verified_fair,
        total_overcharge=result.total_overcharge,
        line_items=items,
        findings=result.findings,
        line_verdicts=result.line_verdicts,
        created_at=stamp,
        updated_at=stamp,
    )


def finding_keys(findings: list[Any]) -> list[tuple[str, int | None]]:
    def key(f: Any) -> tuple[str, int | None]:
        if isinstance(f, dict):
            return (f["rule_code"], f["line_number"])
        return (f.rule_code.value, f.line_number)

    return sorted((key(f) for f in findings), key=str)


def expected_keys(preset: SamplePreset) -> list[tuple[str, int | None]]:
    return sorted(((code.value, line) for code, line in EXPECTED_FINDINGS[preset]), key=str)


# --------------------------------------------------------------------------------------
# 1. Sample generator (offline)
# --------------------------------------------------------------------------------------


class TestSampleGenerator:
    def test_presets_exercise_every_rule(self) -> None:
        planned = {code for spec in SAMPLE_PRESETS.values() for code in spec.expected_rule_codes}
        assert planned == {P, T, U, DUP, DUR, A, G}  # all 7 rules the engine emits
        assert {code for code, _ in EXPECTED_FINDINGS[SamplePreset.HOSPITAL]} == {P, U, DUR, DUP}
        assert {code for code, _ in EXPECTED_FINDINGS[SamplePreset.DIAGNOSTIC]} == {T, U, A}
        assert {code for code, _ in EXPECTED_FINDINGS[SamplePreset.AUTO]} == {P, DUP, G}
        for preset, spec in SAMPLE_PRESETS.items():
            planned_lines = [
                (code, number)
                for number, line in enumerate(spec.lines, start=1)
                for code in line.expected_rules
            ] + [(code, None) for code in spec.document_rules]
            assert sorted(planned_lines, key=str) == sorted(EXPECTED_FINDINGS[preset], key=str)

    @pytest.mark.parametrize("preset", list(SamplePreset))
    def test_pdf_parses_back_exactly(self, preset: SamplePreset, tmp_path: Any) -> None:
        spec = SAMPLE_PRESETS[preset]
        pdf = render_bill_pdf(spec)
        assert pdf.startswith(b"%PDF")
        path = tmp_path / spec.filename
        path.write_bytes(pdf)

        pages, blocks = extract_document_blocks(path)
        assert pages == 1
        extraction = extract_deterministic(blocks)
        assert extraction.vendor_name == spec.vendor_name
        assert extraction.invoice_number == spec.invoice_number
        assert extraction.invoice_date == spec.invoice_date
        assert extraction.admission_days == spec.admission_days
        assert extraction.stated_grand_total == spec.stated_grand_total
        assert len(extraction.items) == len(spec.lines)
        for item, line in zip(extraction.items, spec.lines, strict=True):
            assert item.raw_description == line.description
            assert item.quantity == line.quantity
            assert item.unit_price == line.unit_price
            assert item.line_total == line.line_total
            assert item.tax_rate_applied == line.tax_rate
            assert item.tax_amount == (line.tax_amount or D("0"))

        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            assert SAMPLE_NOTICE in doc[0].get_text()

    def test_rendering_is_deterministic(self) -> None:
        for spec in SAMPLE_PRESETS.values():
            assert render_bill_pdf(spec) == render_bill_pdf(spec)

    def test_scanned_variant_is_a_rotated_jpeg(self) -> None:
        jpeg = render_scanned_jpeg(SAMPLE_PRESETS[SamplePreset.AUTO], degrees=5.0, dpi=150)
        assert jpeg.startswith(b"\xff\xd8\xff")

    @pytest.mark.parametrize("preset", list(SamplePreset))
    def test_engine_raises_exactly_the_planned_violations(self, preset: SamplePreset) -> None:
        report = offline_report(preset)
        assert finding_keys(report.findings) == expected_keys(preset)
        billed, fair, over = EXPECTED_TOTALS[preset]
        assert (report.total_billed, report.total_verified_fair, report.total_overcharge) == (
            D(billed), D(fair), D(over),
        )
        deltas = {
            v.line_number: v.overcharge_delta for v in report.line_verdicts if v.overcharge_delta
        }
        assert deltas == {line: D(value) for line, value in EXPECTED_LINE_DELTAS[preset].items()}


# --------------------------------------------------------------------------------------
# 2. Dispute dossier (offline)
# --------------------------------------------------------------------------------------


class FakePolishMessages:
    def __init__(self, reply: str, stop_reason: str = "end_turn") -> None:
        self.reply, self.stop_reason = reply, stop_reason
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="text", text=self.reply)],
        )


class FakePolishClient:
    def __init__(self, reply: str, stop_reason: str = "end_turn") -> None:
        self.messages = FakePolishMessages(reply, stop_reason)


class TestDisputeLetter:
    def test_money_formatting(self) -> None:
        assert format_money(D("1234567.5"), "INR") == "₹12,34,567.50"
        assert format_money(D("1234567.5"), "USD") == "$1,234,567.50"
        assert format_money(D("0.005"), "INR") == "₹0.01"  # ROUND_HALF_UP
        assert format_money(D("950"), "AED") == "AED 950.00"

    @pytest.mark.parametrize("preset", list(SamplePreset))
    def test_letter_carries_exact_engine_figures(self, preset: SamplePreset) -> None:
        report = offline_report(preset)
        letter = build_dispute_letter(report)
        assert set(letter) == {"subject", "letter_markdown", "total_disputed", "citations"}

        disputed = letter["total_disputed"]
        assert isinstance(disputed, Decimal)
        assert disputed == D(EXPECTED_TOTALS[preset][2]) == report.total_overcharge
        text = letter["letter_markdown"]
        assert f"**{format_money(disputed)}**" in text  # total row
        assert format_money(disputed) in letter["subject"]
        assert report.invoice_number in letter["subject"]
        for delta in EXPECTED_LINE_DELTAS[preset].values():
            assert format_money(D(delta)) in text
        for verdict in report.line_verdicts:
            if verdict.overcharge_delta:
                assert format_money(verdict.billed_line_total) in text
                assert format_money(verdict.fair_line_total) in text
        assert any(EXPECTED_SOURCES[preset] in c for c in letter["citations"])
        for finding in report.findings:
            assert finding.explanation in text
        # The table total equals the sum of its rows (lines + document-level padding).
        rows_sum = sum(
            (v.overcharge_delta for v in report.line_verdicts), D("0")
        ) + sum((f.overcharge_delta for f in report.findings if f.line_number is None), D("0"))
        assert rows_sum == disputed

    def test_letter_is_deterministic(self) -> None:
        report = offline_report(SamplePreset.HOSPITAL)
        assert build_dispute_letter(report) == build_dispute_letter(report)

    def test_fair_bill_disputes_nothing(self) -> None:
        report = offline_report(SamplePreset.HOSPITAL).model_copy(
            update={
                "findings": [],
                "line_verdicts": [],
                "total_overcharge": D("0.00"),
                "total_verified_fair": D("30427.16"),
            }
        )
        letter = build_dispute_letter(report)
        assert letter["total_disputed"] == D("0.00")
        assert letter["subject"].startswith("Request for confirmation")
        assert "no amount is disputed" in letter["letter_markdown"]

    def test_numbers_preserved(self) -> None:
        assert numbers_preserved(
            "₹1,234.50 of ₹9,000.00 (13.7%)", "of ₹9,000.00, ₹1,234.50 (13.7%)"
        )
        assert not numbers_preserved("₹1,234.50", "₹1,235.50")
        assert not numbers_preserved("2 duplicate charges", "two duplicate charges")

    async def test_polish_accepted_when_numbers_survive(self) -> None:
        report = offline_report(SamplePreset.AUTO)
        original = executive_summary(report)
        reworded = original.replace("An itemised audit of", "A line-by-line review of")
        client = FakePolishClient(reworded)
        letter, source = await build_dispute_letter_polished(report, client=client)
        assert source == "claude"
        assert reworded in letter["letter_markdown"]
        assert letter["total_disputed"] == D("3905.00")
        call = client.messages.calls[0]
        assert call["model"] == settings.CLAUDE_MODEL
        assert original in call["messages"][0]["content"]

    async def test_polish_rejected_when_a_number_changes(self) -> None:
        report = offline_report(SamplePreset.AUTO)
        original = executive_summary(report)
        tampered = original.replace("₹3,905.00", "₹3,950.00")
        assert tampered != original
        letter, source = await build_dispute_letter_polished(
            report, client=FakePolishClient(tampered)
        )
        assert source == "deterministic"
        assert original in letter["letter_markdown"]
        assert "₹3,950.00" not in letter["letter_markdown"]

    async def test_polish_rejected_on_refusal_or_markdown(self) -> None:
        report = offline_report(SamplePreset.DIAGNOSTIC)
        original = executive_summary(report)
        for client in (
            FakePolishClient(original, stop_reason="refusal"),
            FakePolishClient("# Heading\n" + original),
        ):
            _, source = await build_dispute_letter_polished(report, client=client)
            assert source == "deterministic"

    async def test_polish_without_key_is_deterministic(self) -> None:
        assert not settings.llm_enabled  # conftest blanks the key
        report = offline_report(SamplePreset.HOSPITAL)
        letter, source = await build_dispute_letter_polished(report)
        assert source == "deterministic"
        assert letter == build_dispute_letter(report)


class TestBenchmarkHarness:
    """The eval corpus and scorer (the run itself needs the database: `python -m eval...`)."""

    def test_corpus_shape(self) -> None:
        docs = build_corpus()
        assert len(docs) == 30
        assert Counter(d.category for d in docs) == {
            "clean": 5,
            "price_ceiling": 6,
            "disguised_duplicate": 5,
            "unbundled_consumable": 5,
            "tax_and_duration": 5,
            "rotated_scan": 4,
        }
        assert len({d.doc_id for d in docs}) == 30
        assert all(d.scanned == (d.category == "rotated_scan") for d in docs)
        planned = {code for d in docs for code in d.spec.expected_rule_codes}
        assert planned == {P, T, U, DUP, DUR, A, G}
        assert all(not d.spec.expected_rule_codes for d in docs if d.category == "clean")
        assert [d.spec for d in build_corpus()] == [d.spec for d in docs]  # seeded

    @pytest.mark.parametrize("doc", build_corpus(), ids=lambda d: d.doc_id)
    def test_ground_truth_matches_the_engine(self, doc: Any) -> None:
        """Each spec's planned findings are what the engine raises on perfect input."""
        spec = doc.spec
        items = ground_truth_items_or_unmatched(spec)
        result = ForensicsEngine().audit(items, spec.stated_grand_total, spec.admission_days, "INR")
        got = Counter(
            (f.rule_code.value, f.line_number) for f in result.findings
        )
        assert got == expected_rule_keys(spec)

    def test_scorer_counts_misses_and_false_positives(self) -> None:
        spec = SAMPLE_PRESETS[SamplePreset.HOSPITAL]
        items = ground_truth_items(spec)
        assert align(spec.lines, items) == {i: i for i in range(len(spec.lines))}
        wrong_total = items[0].model_copy(update={"line_total": D("1.00")})
        assert 0 not in align(spec.lines, [wrong_total, *items[1:]])
        renamed = items[2].model_copy(update={"raw_description": "Completely different text"})
        assert 2 not in align(spec.lines, [*items[:2], renamed, *items[3:]]).values()
        assert descriptions_match("Complete Haemogram", "COMPLETE HAEMOGRAM")
        assert descriptions_match("Wheel Alignment & Balancing", "Wheel Alignment Balancing")
        assert not descriptions_match("Lipid Profile", "Liver Function Test (LFT)")

        assert ratio(3, 4) == D("0.7500") and ratio(0, 0) == D("1.0000")
        assert f1(D("1.0000"), D("0.5000")) == D("0.6667")
        samples = [ms * 1_000_000 for ms in (10, 20, 30, 40, 1000)]
        assert percentile_ms(samples, 50) == 30
        assert percentile_ms(samples, 95) == 1000


def ground_truth_items_or_unmatched(spec: BillSpec) -> list[ResolvedLineItem]:
    """Like `ground_truth_items`, but out-of-catalogue lines stay unmatched."""
    items: list[ResolvedLineItem] = []
    for number, line in enumerate(spec.lines, start=1):
        if line.expected_sku is not None:
            single = BillSpec(**{**_spec_fields(spec), "lines": (line,)})
            items.append(ground_truth_items(single)[0].model_copy(update={"line_number": number}))
            continue
        items.append(
            ResolvedLineItem(
                line_number=number,
                raw_description=line.description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                tax_rate_applied=line.tax_rate,
                tax_amount=line.tax_amount or D("0"),
                line_total=line.line_total,
                match_method=MatchMethod.UNMATCHED,
                match_confidence="0",
            )
        )
    return items


def _spec_fields(spec: BillSpec) -> dict[str, Any]:
    return {name: getattr(spec, name) for name in BillSpec.__dataclass_fields__}


# --------------------------------------------------------------------------------------
# 3. Live API + worker (PostgreSQL + Redis)
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_infra() -> Iterator[None]:
    problem = asyncio.run(_infra_problem())
    if problem is not None:
        pytest.skip(problem)
    asyncio.run(_seed())
    yield


@pytest.fixture
async def queue() -> RecordingQueue:
    return RecordingQueue()


@pytest.fixture
async def client(live_infra: None, queue: RecordingQueue) -> AsyncIterator[AsyncClient]:
    app.state.arq_pool = queue
    created: list[str] = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        http.created_jobs = created  # type: ignore[attr-defined]
        yield http
        for job_id in created:
            await http.delete(f"/api/v1/jobs/{job_id}")
    app.state.arq_pool = None


@pytest.fixture
async def redis_client(live_infra: None) -> AsyncIterator[Redis]:
    redis = Redis.from_url(settings.REDIS_URL)
    yield redis
    await redis.aclose()


async def start_sample(http: AsyncClient, preset: str) -> Any:
    response = await http.post(f"/api/v1/jobs/samples/{preset}")
    if response.status_code == 202:
        http.created_jobs.append(response.json()["job_id"])  # type: ignore[attr-defined]
    return response


@pytest.mark.live_db
class TestLiveSamples:
    @pytest.mark.parametrize("preset", list(SamplePreset))
    async def test_sample_runs_through_the_real_worker(
        self,
        preset: SamplePreset,
        client: AsyncClient,
        queue: RecordingQueue,
        redis_client: Redis,
    ) -> None:
        spec = SAMPLE_PRESETS[preset]
        accepted = await start_sample(client, preset.value)
        assert accepted.status_code == 202
        body = accepted.json()
        assert body["status"] == "QUEUED" and body["cached"] is False
        assert body["filename"] == spec.filename
        job_id = body["job_id"]
        assert queue.jobs == [("process_audit_job", (job_id,), {"_job_id": f"audit:{job_id}"})]

        # Not completed yet: no dispute letter.
        early = await client.get(f"/api/v1/jobs/{job_id}/dispute-letter")
        assert early.status_code == 400
        assert "completed audit" in early.json()["detail"]

        outcome = await process_audit_job({"redis": redis_client}, job_id)
        assert outcome["status"] == "COMPLETED", outcome

        report = (await client.get(f"/api/v1/jobs/{job_id}")).json()
        assert report["status"] == "COMPLETED"
        assert report["vendor_name"] == spec.vendor_name
        assert report["admission_days"] == spec.admission_days
        assert finding_keys(report["findings"]) == expected_keys(preset)
        billed, fair, over = EXPECTED_TOTALS[preset]
        assert D(report["total_billed"]) == D(billed)
        assert D(report["total_verified_fair"]) == D(fair)
        assert D(report["total_overcharge"]) == D(over)
        skus = [item["reference"]["sku_code"] for item in report["line_items"]]
        assert skus == [line.expected_sku for line in spec.lines]

        letter = (await client.get(f"/api/v1/jobs/{job_id}/dispute-letter")).json()
        assert letter["job_id"] == job_id
        assert letter["currency"] == "INR"
        assert letter["summary_source"] == "deterministic"
        assert isinstance(letter["total_disputed"], str)  # Decimal on the wire
        assert D(letter["total_disputed"]) == D(over)
        markdown = letter["letter_markdown"]
        assert f"**{format_money(D(over))}**" in markdown
        for delta in EXPECTED_LINE_DELTAS[preset].values():
            assert format_money(D(delta)) in markdown
        assert any(EXPECTED_SOURCES[preset] in c for c in letter["citations"])

        polished = (
            await client.get(f"/api/v1/jobs/{job_id}/dispute-letter", params={"polish": "true"})
        ).json()
        assert polished["summary_source"] == "deterministic"  # no API key in tests
        assert polished["letter_markdown"] == markdown

    async def test_unknown_preset_and_missing_job(self, client: AsyncClient) -> None:
        assert (await client.post("/api/v1/jobs/samples/spaceship")).status_code == 422
        missing = await client.get(f"/api/v1/jobs/{uuid.uuid4()}/dispute-letter")
        assert missing.status_code == 404

    async def test_sample_queue_outage_marks_job_failed(self, client: AsyncClient) -> None:
        class DownQueue:
            async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
                raise ConnectionError("redis is down")

        app.state.arq_pool = DownQueue()
        response = await client.post("/api/v1/jobs/samples/hospital")
        assert response.status_code == 503
        jobs = (await client.get("/api/v1/jobs")).json()
        filename = SAMPLE_PRESETS[SamplePreset.HOSPITAL].filename
        failed = next(j for j in jobs if j["filename"] == filename)
        assert failed["status"] == "FAILED"
        client.created_jobs.append(failed["job_id"])  # type: ignore[attr-defined]


@pytest.mark.live_db
class TestLiveReference:
    async def test_list_items(self, client: AsyncClient) -> None:
        items = (await client.get("/api/v1/reference/items")).json()
        skus = {item["sku_code"] for item in items}
        assert {entry.sku_code for entry in REFERENCE_CATALOG} <= skus
        assert all(isinstance(item["ceiling_price"], str) for item in items)
        panto = next(item for item in items if item["sku_code"] == "PH-PANTO-40-INJ")
        assert panto["ceiling_price"] == "52.80"
        assert panto["regulatory_source"] == "NPPA_DPCO_2025"

    async def test_filters_and_limit(self, client: AsyncClient) -> None:
        by_alias = (await client.get("/api/v1/reference/items", params={"q": "pantop"})).json()
        assert "PH-PANTO-40-INJ" in {item["sku_code"] for item in by_alias}

        diagnostic = (
            await client.get("/api/v1/reference/items", params={"category": "DIAGNOSTIC"})
        ).json()
        assert diagnostic and {item["category"] for item in diagnostic} == {"DIAGNOSTIC"}

        limited = (await client.get("/api/v1/reference/items", params={"limit": 5})).json()
        assert len(limited) == 5

        # LIKE wildcards are escaped: "%" matches a literal percent sign only.
        percent = (await client.get("/api/v1/reference/items", params={"q": "%"})).json()
        assert percent
        assert all("%" in item["canonical_name"] + " ".join(item["aliases"]) for item in percent)

        bad = await client.get("/api/v1/reference/items", params={"category": "SPACESHIP"})
        assert bad.status_code == 422

    @pytest.mark.parametrize(
        ("raw", "sku", "multiplier", "ceiling"),
        [
            ("INJ PANTOP 40 IV", "PH-PANTO-40-INJ", 1, "52.80"),
            ("AUGMENTIN 625 (1X10)", "PH-AMOXCLAV-625-TAB", 10, "204.00"),
            ("CBC BLOOD TEST", "DX-CBC", 1, "150.00"),
        ],
    )
    async def test_match_explains_the_resolver(
        self, client: AsyncClient, raw: str, sku: str, multiplier: int, ceiling: str
    ) -> None:
        response = await client.post("/api/v1/reference/test-match", json={"raw_description": raw})
        assert response.status_code == 200
        body = response.json()
        assert body["raw_description"] == raw
        assert body["expanded_query"]
        assert body["pack_multiplier"] == multiplier
        assert body["confidence_threshold"] == "0.5500"
        match = body["match"]
        assert match["reference"]["sku_code"] == sku
        assert match["effective_ceiling_price"] == ceiling
        assert D(match["match_confidence"]) >= D("0.55")
        ranks = [candidate["rank"] for candidate in body["candidates"]]
        assert ranks == list(range(1, len(ranks) + 1))
        scores = [D(candidate["fused_score"]) for candidate in body["candidates"]]
        assert scores == sorted(scores, reverse=True)

    async def test_dosage_tokens_and_category_hint(self, client: AsyncClient) -> None:
        body = (
            await client.post(
                "/api/v1/reference/test-match",
                json={
                    "raw_description": "Pantoprazole 40mg Injection",
                    "category_hint": "PHARMACY",
                },
            )
        ).json()
        assert body["dosage_tokens"]
        assert any("40" in token for token in body["dosage_tokens"])
        assert body["match"]["reference"]["sku_code"] == "PH-PANTO-40-INJ"

    async def test_unrelated_text_abstains(self, client: AsyncClient) -> None:
        body = (
            await client.post(
                "/api/v1/reference/test-match", json={"raw_description": "MOBILE PHONE RECHARGE"}
            )
        ).json()
        assert body["match"]["match_method"] == "UNMATCHED"
        assert body["match"]["reference"] is None
        assert D(body["match"]["match_confidence"]) < D("0.55")

    async def test_match_validation(self, client: AsyncClient) -> None:
        empty = await client.post("/api/v1/reference/test-match", json={"raw_description": ""})
        assert empty.status_code == 422
        hint = await client.post(
            "/api/v1/reference/test-match",
            json={"raw_description": "CBC", "category_hint": "SPACESHIP"},
        )
        assert hint.status_code == 422
