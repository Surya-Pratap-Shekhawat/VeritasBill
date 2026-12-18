"""Step 2 verification: normaliser, embeddings, catalogue, seeder and hybrid entity resolver.

Unit tests run anywhere. Tests marked `live_db` need the docker-compose PostgreSQL with
`alembic upgrade head` applied; they seed the catalogue idempotently and skip if the database
is unreachable. Embedding tests need the bge-small model (downloaded on first use).
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.data.reference_catalog import REFERENCE_CATALOG, CatalogEntry
from app.models.forensics import ItemCategory, MatchMethod, ReferenceItem, UnitOfMeasure
from app.schemas.contracts import RawExtractedItem, ResolvedLineItem
from app.scripts.seed_reference_data import count_reference_items, seed_reference_data
from app.services.embeddings import EMBEDDING_DIM, EmbeddingService, get_embedding_service
from app.services.entity_resolver import (
    CATEGORY_BOOST,
    DOSAGE_CONFLICT_PENALTY,
    MAX_RRF,
    Candidate,
    EntityResolver,
    confidence_for,
    effective_ceiling,
    prepare_query,
    rrf_score,
    score_candidates,
)
from app.services.text_normalizer import (
    dosages_conflict,
    expand_domain_abbreviations,
    extract_dosage_tokens,
    extract_pack_multiplier,
    normalize_match_key,
)


def _raw(description: str, line_number: int = 1) -> RawExtractedItem:
    return RawExtractedItem(
        line_number=line_number,
        raw_description=description,
        quantity="1",
        unit_price="₹204.00",
        line_total="204.00",
    )


def _ref(
    sku: str,
    name: str,
    category: ItemCategory = ItemCategory.PHARMACY,
    uom: UnitOfMeasure = UnitOfMeasure.TAB,
    ceiling: str = "10.00",
) -> ReferenceItem:
    return ReferenceItem(
        id=uuid.uuid4(),
        sku_code=sku,
        canonical_name=name,
        aliases=[],
        category=category.value,
        unit_of_measure=uom.value,
        ceiling_price=Decimal(ceiling),
        expected_tax_rate=Decimal("12.00"),
        regulatory_source="TEST",
        is_bundled_item=False,
    )


# ======================================================================================
# 1. Abbreviation expansion, dosage extraction and pack multipliers (pure)
# ======================================================================================


class TestTextNormalizer:
    def test_spec_example_augmentin_line(self) -> None:
        raw = "TAB AUGMNTN 625 DUO (1X10)"
        assert extract_pack_multiplier(raw) == 10
        assert extract_dosage_tokens(raw) == {"625mg"}
        expanded = expand_domain_abbreviations(raw)
        assert expanded.startswith("TABLET ")
        assert expanded == "TABLET AUGMNTN 625 DUO"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("INJ PANTOP 40 IV", "INJECTION PANTOP 40 INTRAVENOUS"),
            ("Inj. Pantop 40 IV  BATCH: AB12 EXP 12/26", "INJECTION PANTOP 40 INTRAVENOUS"),
            ("CAP OMEZ 20 HSN 3004 GST 12% MRP: Rs. 45.00", "CAPSULE OMEZ 20"),
            ("SYP CALPOL", "SYRUP CALPOL"),
            ("OINT SOLN IM", "OINTMENT SOLUTION INTRAMUSCULAR"),
            ("CBC LFT KFT RFT", "COMPLETE BLOOD COUNT LIVER FUNCTION TEST KIDNEY FUNCTION TEST "
             "RENAL FUNCTION TEST"),
            ("USG ECG CXR", "ULTRASOUND ELECTROCARDIOGRAM CHEST X-RAY"),
            ("OT CHARGES ICU", "OPERATION THEATRE CHARGES INTENSIVE CARE UNIT"),
            ("FRT BRK PAD ASSY R&R", "FRONT BRAKE PAD ASSEMBLY REMOVE AND REPLACE"),
            ("RR BRK SHOE", "REAR BRAKE SHOE"),
            ("SYN ENG OIL 5W-30", "SYNTHETIC ENGINE OIL 5W30"),
            ("OIL FILT", "OIL FILTER"),
            ("Engine Oil & Filter", "ENGINE OIL AND FILTER"),
        ],
    )
    def test_expansion(self, raw: str, expected: str) -> None:
        assert expand_domain_abbreviations(raw) == expected

    def test_expansion_is_whole_word_only(self) -> None:
        # TABLET, CAPTOPRIL, ENGAGE, ITEM, ROTATE, FILTER must not be re-expanded.
        out = expand_domain_abbreviations("TABLET CAPTOPRIL ENGAGE ITEM ROTATE FILTER")
        assert out == "TABLET CAPTOPRIL ENGAGE ITEM ROTATE FILTER"

    def test_expansion_is_single_pass(self) -> None:
        # "INTENSIVE CARE UNIT" contains no abbreviation, so expanding twice is stable.
        once = expand_domain_abbreviations("ICU TAB")
        assert expand_domain_abbreviations(once) == once

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("TAB PARACETAMOL 650MG", {"650mg"}),
            ("Amoxicillin 500mg + Clavulanic Acid 125 mg Tablet", {"500mg", "125mg"}),
            ("Inj Ceftriaxone 1g", {"1000mg"}),
            ("Inj Ceftriaxone 1000 MG", {"1000mg"}),
            ("Ceftriaxone 1 GM", {"1000mg"}),
            ("Vitamin B12 500mcg", {"500mcg"}),
            ("Insulin Glargine 100IU/ml Cartridge", {"100iu"}),
            ("Sodium Chloride 0.9% IV Infusion 500ml", {"0.9%", "500ml"}),
            ("Fully Synthetic Engine Oil 5W30 (1L)", {"5w30", "1000ml"}),
            ("Engine Oil 5W-30", {"5w30"}),
            ("INJ PANTOP 40 IV", {"40mg"}),  # bare strength + dose form
            ("DOLO 650", set()),  # bare number, no dose form: not assumed to be mg
            ("Surgical Face Mask 3-Ply", set()),
            ("2D Echocardiography", set()),
            ("TAB DOLO 650 GST 12% MRP 30.50 (1X15)", {"650mg"}),  # noise and pack ignored
        ],
    )
    def test_dosage_tokens(self, raw: str, expected: set[str]) -> None:
        assert extract_dosage_tokens(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("AUGMENTIN 625 DUO (1X10)", 10),
            ("AUGMENTIN 625 DUO 1*10", 10),
            ("AUGMENTIN 625 DUO 1 x 10", 10),
            ("TAB CROCIN 10'S", 10),
            ("TAB CROCIN 10’s", 10),
            ("TAB CROCIN 15S", 15),
            ("CROCIN 500 STRIP OF 10", 10),
            ("GLOVES PACK OF 15", 15),
            ("WIPES BOX OF 6", 6),
            ("PAN 40 (10 TABS)", 10),
            ("BOX 10X10", 100),
            ("BOX 50X50", 500),  # clamped
            ("TAB PARACETAMOL 650MG", 1),
            ("Fully Synthetic Engine Oil 5W30 (1L)", 1),
            ("2D ECHO", 1),
            ("0X10", 1),
        ],
    )
    def test_pack_multiplier(self, raw: str, expected: int) -> None:
        assert extract_pack_multiplier(raw) == expected

    @pytest.mark.parametrize(
        ("left", "right", "conflict"),
        [
            ({"650mg"}, {"500mg"}, True),
            ({"650mg"}, {"650mg"}, False),
            ({"625mg"}, {"500mg", "125mg"}, False),  # combination total
            ({"600mg"}, {"500mg", "125mg"}, True),
            ({"100iu", "3ml"}, {"100iu"}, False),  # unit only on one side is ignored
            ({"5w30"}, {"5w40"}, True),
            (set(), {"500mg"}, False),
            ({"40mg"}, set(), False),
        ],
    )
    def test_dosage_conflicts(self, left: set[str], right: set[str], conflict: bool) -> None:
        assert dosages_conflict(left, right) is conflict
        assert dosages_conflict(right, left) is conflict

    def test_match_key_folds_case_and_punctuation(self) -> None:
        assert normalize_match_key("Complete Blood Count (CBC)") == "complete blood count cbc"
        assert normalize_match_key("  DOLO-650  ") == "dolo 650"

    def test_prepare_query(self) -> None:
        q = prepare_query("TAB AUGMNTN 625 DUO (1X10)")
        assert q.pack_multiplier == 10
        assert q.dosages == {"625mg"}
        assert "tab augmntn 625 duo" in q.match_keys
        assert "tablet augmntn 625 duo" in q.match_keys


# ======================================================================================
# 2. RRF scoring, dosage guard, category boost and confidence (pure, Decimal-only)
# ======================================================================================


class TestScoring:
    def test_rrf_formula(self) -> None:
        assert rrf_score(1, 1) == MAX_RRF == Decimal(2) / Decimal(61)
        assert rrf_score(1, None) == Decimal(1) / Decimal(61) + Decimal(1) / Decimal(160)
        assert rrf_score(None, None) == Decimal(2) / Decimal(160)
        assert isinstance(rrf_score(3, 7), Decimal)

    def test_dosage_guard_demotes_wrong_strength(self) -> None:
        pcm500 = Candidate(
            _ref("PCM500", "Paracetamol 500mg Tablet"),
            lexical_rank=1, vector_rank=1,
            lexical_similarity=Decimal("0.9"), vector_similarity=Decimal("0.9"),
        )
        pcm650 = Candidate(
            _ref("PCM650", "Paracetamol 650mg Tablet"),
            lexical_rank=2, vector_rank=2,
            lexical_similarity=Decimal("0.8"), vector_similarity=Decimal("0.85"),
        )
        ranked = score_candidates([pcm500, pcm650], frozenset({"650mg"}))
        assert ranked[0].reference.sku_code == "PCM650"
        guarded = next(s for s in ranked if s.reference.sku_code == "PCM500")
        assert guarded.dosage_conflict
        assert guarded.score == rrf_score(1, 1) * DOSAGE_CONFLICT_PENALTY

    def test_guarded_winner_is_never_confident(self) -> None:
        only_500 = Candidate(
            _ref("PCM500", "Paracetamol 500mg Tablet"),
            lexical_rank=1, vector_rank=1,
            lexical_similarity=Decimal("1"), vector_similarity=Decimal("1"),
        )
        best = score_candidates([only_500], frozenset({"650mg"}))[0]
        assert confidence_for(best) <= DOSAGE_CONFLICT_PENALTY

    def test_category_boost_breaks_ties(self) -> None:
        labor = Candidate(
            _ref("AL1", "Front Brake Pad Set Replacement Labor", ItemCategory.AUTO_LABOR),
            lexical_rank=2, vector_rank=1,
        )
        part = Candidate(
            _ref("AP1", "Front Brake Pad Set (OEM)", ItemCategory.AUTO_PART),
            lexical_rank=1, vector_rank=2,
        )
        assert rrf_score(2, 1) == rrf_score(1, 2)
        ranked = score_candidates([labor, part], frozenset(), category_hint="auto_part")
        assert ranked[0].reference.sku_code == "AP1"
        assert ranked[0].category_boosted
        assert ranked[0].score == rrf_score(1, 2) + CATEGORY_BOOST

    def test_confidence_is_capped_by_absolute_evidence(self) -> None:
        # Rank 1 in both lists, but only weakly similar: RRF alone would say 1.0.
        weak = Candidate(
            _ref("X", "AC Gas Refrigerant Recharge", ItemCategory.AUTO_LABOR, UnitOfMeasure.UNIT),
            lexical_rank=1, vector_rank=1,
            lexical_similarity=Decimal("0.23"), vector_similarity=Decimal("0.63"),
        )
        best = score_candidates([weak], frozenset())[0]
        assert best.score / MAX_RRF == 1
        assert confidence_for(best) < Decimal("0.55")

    def test_confidence_of_nothing_is_zero(self) -> None:
        assert confidence_for(None) == Decimal("0.0000")

    @pytest.mark.parametrize(
        ("uom", "mult", "expected"),
        [
            (UnitOfMeasure.TAB, 10, Decimal("204.00")),
            (UnitOfMeasure.VIAL, 5, Decimal("102.00")),
            (UnitOfMeasure.UNIT, 2, Decimal("40.80")),
            (UnitOfMeasure.TAB, 1, Decimal("20.40")),
            (UnitOfMeasure.STRIP, 10, Decimal("20.40")),  # already a pack price
            (UnitOfMeasure.DAY, 3, Decimal("20.40")),
        ],
    )
    def test_effective_ceiling(self, uom: UnitOfMeasure, mult: int, expected: Decimal) -> None:
        ref = _ref("A", "Amoxicillin", uom=uom, ceiling="20.40")
        result = effective_ceiling(ref, mult)
        assert result == expected
        assert isinstance(result, Decimal)
        assert result.as_tuple().exponent == -2


# ======================================================================================
# 3. Contracts stay backward compatible
# ======================================================================================


class TestResolvedLineItemContract:
    def test_new_fields_default_to_none(self) -> None:
        item = ResolvedLineItem.model_validate(
            {"line_number": 1, "raw_description": "x", "quantity": "1",
             "unit_price": "1", "line_total": "1"}
        )
        assert item.unit_of_measure is None
        assert item.effective_ceiling_price is None

    def test_effective_ceiling_is_cleaned_money(self) -> None:
        item = ResolvedLineItem.model_validate(
            {"line_number": 1, "raw_description": "x", "quantity": "1", "unit_price": "1",
             "line_total": "1", "unit_of_measure": "TAB", "effective_ceiling_price": "₹204"}
        )
        assert item.effective_ceiling_price == Decimal("204.00")


# ======================================================================================
# 4. Reference catalogue integrity
# ======================================================================================


class TestReferenceCatalog:
    def test_size_and_category_coverage(self) -> None:
        assert len(REFERENCE_CATALOG) >= 65
        counts: dict[ItemCategory, int] = {}
        for entry in REFERENCE_CATALOG:
            counts[entry.category] = counts.get(entry.category, 0) + 1
        assert counts[ItemCategory.PHARMACY] >= 25
        assert counts[ItemCategory.DIAGNOSTIC] >= 15
        assert counts[ItemCategory.CONSUMABLE] >= 10
        assert counts[ItemCategory.PROCEDURE] >= 5
        assert counts[ItemCategory.AUTO_LABOR] + counts[ItemCategory.AUTO_PART] >= 10

    def test_money_is_decimal_and_skus_unique(self) -> None:
        skus = [e.sku_code for e in REFERENCE_CATALOG]
        assert len(skus) == len(set(skus))
        for entry in REFERENCE_CATALOG:
            assert isinstance(entry.ceiling_price, Decimal)
            assert isinstance(entry.expected_tax_rate, Decimal)
            assert entry.ceiling_price.as_tuple().exponent == -2
            assert isinstance(entry.unit_of_measure, UnitOfMeasure)

    def test_exact_lookup_keys_are_unambiguous(self) -> None:
        owners: dict[str, str] = {}
        for entry in REFERENCE_CATALOG:
            for name in (entry.canonical_name, *entry.aliases):
                key = normalize_match_key(name)
                assert owners.setdefault(key, entry.sku_code) == entry.sku_code, key

    def test_spec_anchor_entries(self) -> None:
        by_name = {e.canonical_name: e for e in REFERENCE_CATALOG}
        amox = by_name["Amoxicillin 500mg + Clavulanic Acid 125mg Tablet"]
        assert amox.ceiling_price == Decimal("20.40")
        assert amox.expected_tax_rate == Decimal("5.00")  # 56th GST Council: 5% from 22 Sept 2025
        assert amox.unit_of_measure is UnitOfMeasure.TAB
        assert set(amox.aliases) >= {"Augmentin 625 Duo", "Moxikind-CV 625", "Clavam 625"}
        assert by_name["Insulin Glargine 100IU/ml Cartridge"].expected_tax_rate == Decimal("5.00")
        assert by_name["Surgical Face Mask 3-Ply"].is_bundled_item
        assert not by_name["Drug Eluting Coronary Stent"].is_bundled_item
        assert all(
            e.expected_tax_rate == 0 for e in REFERENCE_CATALOG
            if e.category is ItemCategory.DIAGNOSTIC
        )

    def test_invalid_entries_rejected(self) -> None:
        with pytest.raises(TypeError):
            CatalogEntry("X", "X", ItemCategory.PHARMACY, UnitOfMeasure.TAB,
                         1.5, Decimal("12"), "S")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="2 decimals"):
            CatalogEntry("X", "X", ItemCategory.PHARMACY, UnitOfMeasure.TAB,
                         Decimal("1.234"), Decimal("12"), "S")


# ======================================================================================
# 5. Embedding service
# ======================================================================================


@pytest.fixture(scope="module")
def embedder() -> EmbeddingService:
    service = get_embedding_service()
    try:
        service.embed_text("warm up")
    except Exception as exc:  # model download or ONNX runtime unavailable
        pytest.skip(f"embedding model unavailable: {exc}")
    return service


class TestEmbeddingService:
    def test_singleton(self) -> None:
        instances: list[EmbeddingService] = []
        threads = [
            threading.Thread(target=lambda: instances.append(EmbeddingService()))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert all(i is get_embedding_service() for i in instances)

    def test_vectors_are_normalised_384_floats(self, embedder: EmbeddingService) -> None:
        vectors = embedder.embed_texts(["Paracetamol 650mg Tablet", "Wiper Blade Pair"])
        assert len(vectors) == 2
        for vec in vectors:
            assert len(vec) == EMBEDDING_DIM
            assert all(isinstance(x, float) for x in vec)
            assert abs(sum(x * x for x in vec) - 1.0) < 1e-4

    def test_deterministic_and_async_equivalent(self, embedder: EmbeddingService) -> None:
        a = embedder.embed_text("Pantoprazole 40mg Injection")
        b = asyncio.run(embedder.aembed_text("Pantoprazole 40mg Injection"))
        assert max(abs(x - y) for x, y in zip(a, b, strict=True)) < 1e-6

    def test_rejects_bad_input(self, embedder: EmbeddingService) -> None:
        assert embedder.embed_texts([]) == []
        with pytest.raises(ValueError):
            embedder.embed_texts(["ok", "   "])
        with pytest.raises(TypeError):
            embedder.embed_texts("not a list")  # type: ignore[arg-type]


# ======================================================================================
# 6. Live PostgreSQL integration (seeded catalogue + resolver)
# ======================================================================================


def _new_engine() -> AsyncEngine:
    # NullPool: each test runs on its own event loop, so connections must not be pooled.
    return create_async_engine(settings.DATABASE_URL, poolclass=NullPool)


async def _database_ready() -> str | None:
    engine = _new_engine()
    try:
        async with engine.connect() as conn:
            table = await conn.scalar(text("SELECT to_regclass('public.reference_items')"))
            if table is None:
                return "reference_items table missing (run `alembic upgrade head`)"
            return None
    except Exception as exc:
        return f"PostgreSQL unreachable: {exc.__class__.__name__}: {exc}"
    finally:
        await engine.dispose()


async def _seed_once() -> None:
    engine = _new_engine()
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await seed_reference_data(session)
            await session.commit()
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def seeded_db(embedder: EmbeddingService) -> Iterator[None]:
    problem = asyncio.run(_database_ready())
    if problem is not None:
        pytest.skip(problem)
    asyncio.run(_seed_once())
    yield


@pytest.fixture
async def db(seeded_db: None) -> AsyncIterator[AsyncSession]:
    engine = _new_engine()
    session = AsyncSession(engine, expire_on_commit=False)
    try:
        yield session
    finally:
        await session.rollback()
        await session.close()
        await engine.dispose()


@pytest.fixture(scope="module")
def resolver(embedder: EmbeddingService) -> EntityResolver:
    return EntityResolver(embedder=embedder)


@pytest.mark.live_db
class TestLiveResolver:
    async def test_hybrid_rrf_resolves_abbreviated_injection(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        result = await resolver.resolve_item(db, _raw("INJ PANTOP 40 IV"))
        assert result.reference is not None
        assert result.reference.canonical_name == "Pantoprazole 40mg Injection"
        assert result.match_method in {MatchMethod.TRIGRAM, MatchMethod.VECTOR}  # Tier 2
        assert result.match_confidence is not None
        assert result.match_confidence >= Decimal("0.60")
        assert result.unit_of_measure == "VIAL"

    async def test_dosage_guard_picks_correct_strength(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        result = await resolver.resolve_item(db, _raw("TAB PARACETAMOL 650MG"))
        assert result.reference is not None
        assert result.reference.canonical_name == "Paracetamol 650mg Tablet"

    async def test_dosage_guard_never_falls_back_to_wrong_strength(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        # Remove the 650mg item inside this session's transaction (rolled back by the fixture),
        # so only Paracetamol 500mg remains. The guard must abstain rather than match it.
        await db.execute(delete(ReferenceItem).where(ReferenceItem.sku_code == "PH-PCM-650-TAB"))
        result = await resolver.resolve_item(db, _raw("TAB PARACETAMOL 650MG"))
        assert result.match_method is MatchMethod.UNMATCHED
        assert result.matched_reference_id is None
        outcome = await resolver.explain(db, "TAB PARACETAMOL 650MG")
        pcm500 = next(s for s in outcome.ranked if s.reference.sku_code == "PH-PCM-500-TAB")
        assert pcm500.dosage_conflict

    async def test_pack_size_scales_ceiling(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        result = await resolver.resolve_item(db, _raw("AUGMENTIN 625 DUO (1X10)"))
        assert result.reference is not None
        assert result.reference.canonical_name == "Amoxicillin 500mg + Clavulanic Acid 125mg Tablet"
        assert result.match_method is MatchMethod.ALIAS
        assert result.match_confidence == Decimal("1.0000")
        assert result.effective_ceiling_price == Decimal("204.00")
        assert result.reference.ceiling_price == Decimal("20.40")

    async def test_misspelled_brand_with_pack_resolves_via_hybrid(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        result = await resolver.resolve_item(db, _raw("TAB AUGMNTN 625 DUO (1X10)"))
        assert result.reference is not None
        assert result.reference.sku_code == "PH-AMOXCLAV-625-TAB"
        assert result.effective_ceiling_price == Decimal("204.00")

    @pytest.mark.parametrize(
        "raw",
        [
            "ARTISANAL SOURDOUGH CROISSANT",
            "MOBILE PHONE RECHARGE",  # ranks 1st in both lists for AC gas recharge
            "CHICKEN BIRYANI",
            "INJ CEFTRIAXONE 2G",  # right drug, strength not in the catalogue
        ],
    )
    async def test_abstains_on_unknown_items(
        self, db: AsyncSession, resolver: EntityResolver, raw: str
    ) -> None:
        result = await resolver.resolve_item(db, _raw(raw))
        assert result.match_method is MatchMethod.UNMATCHED
        assert result.matched_reference_id is None
        assert result.reference is None
        assert result.effective_ceiling_price is None
        assert result.match_confidence is not None
        assert result.match_confidence < Decimal("0.55")

    @pytest.mark.parametrize(
        ("raw", "sku", "method"),
        [
            ("PH-PCM-650-TAB", "PH-PCM-650-TAB", MatchMethod.EXACT_SKU),
            ("paracetamol 650mg tablet", "PH-PCM-650-TAB", MatchMethod.EXACT_SKU),
            ("DOLO 650", "PH-PCM-650-TAB", MatchMethod.ALIAS),
            ("Inj Ceftriaxone 1000mg", "PH-CEFTRI-1G-INJ", MatchMethod.ALIAS),
            ("CXR PA VIEW", "DX-CXR-PA", MatchMethod.ALIAS),
        ],
    )
    async def test_tier1_exact_and_alias(
        self, db: AsyncSession, resolver: EntityResolver, raw: str, sku: str, method: MatchMethod
    ) -> None:
        result = await resolver.resolve_item(db, _raw(raw))
        assert result.reference is not None
        assert result.reference.sku_code == sku
        assert result.match_method is method
        assert result.match_confidence == Decimal("1.0000")

    async def test_batch_preserves_order_and_line_fields(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        lines = [
            "TAB DOLO 650 15S",
            "ARTISANAL SOURDOUGH CROISSANT",
            "USG WHOLE ABDOMEN",
            "SYN ENG OIL 5W30 1L",
        ]
        items = [_raw(line, line_number=i) for i, line in enumerate(lines, start=1)]
        results = await resolver.resolve_batch(db, items)
        assert [r.line_number for r in results] == [1, 2, 3, 4]
        assert [r.raw_description for r in results] == lines
        assert results[0].reference is not None
        assert results[0].reference.sku_code == "PH-PCM-650-TAB"
        assert results[0].effective_ceiling_price == Decimal("30.60")  # 15 x 2.04
        assert results[1].match_method is MatchMethod.UNMATCHED
        assert results[2].reference is not None
        assert results[2].reference.sku_code == "DX-USG-ABD"
        assert results[3].reference is not None
        assert results[3].reference.sku_code == "AP-OIL-5W30-1L"
        assert all(r.unit_price == Decimal("204.00") for r in results)

    async def test_resolution_is_deterministic(
        self, db: AsyncSession, resolver: EntityResolver
    ) -> None:
        first = await resolver.resolve_item(db, _raw("TAB CROCIN 650"))
        second = await resolver.resolve_item(db, _raw("TAB CROCIN 650"))
        assert first.model_dump() == second.model_dump()


@pytest.mark.live_db
class TestSeederIdempotency:
    async def test_running_twice_keeps_row_counts(self, db: AsyncSession) -> None:
        before = await count_reference_items(db)
        first = await seed_reference_data(db)
        await db.commit()
        middle = await count_reference_items(db)
        second = await seed_reference_data(db)
        await db.commit()
        after = await count_reference_items(db)

        assert before == middle == after
        assert before >= len(REFERENCE_CATALOG)
        assert first.inserted == 0  # the module fixture already seeded
        assert second.inserted == 0
        assert second.updated == 0
        assert second.unchanged == len(REFERENCE_CATALOG)

    async def test_every_catalogue_row_has_an_embedding(self, db: AsyncSession) -> None:
        missing = await db.scalar(
            text(
                "SELECT count(*) FROM reference_items "
                "WHERE embedding IS NULL AND sku_code = ANY(:s)"
            ),
            {"s": [e.sku_code for e in REFERENCE_CATALOG]},
        )
        assert missing == 0
