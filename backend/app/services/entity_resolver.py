"""Hybrid entity resolution: map a raw bill line to one catalogue `ReferenceItem`, or abstain.

The resolver only *identifies* the item. It never compares prices or decides on overcharges;
that is the job of `app.forensics`. It is deterministic for a fixed database state and model.

Tier 1: exact lookup
    SKU code, canonical name or alias equal to the cleaned description (case and punctuation
    folded identically in Python and SQL). Returns immediately with confidence 1.0 when exactly
    one item matches and its strength does not conflict with the line's.

Tier 2: hybrid retrieval with Reciprocal Rank Fusion
    * lexical: pg_trgm similarity of the query (expanded and cleaned forms) against the
      canonical name and each alias; similarity > 0.12; top 20;
    * semantic: pgvector cosine distance to the bge-small query embedding; top 20;
    * RRF: 1/(60 + lexical_rank) + 1/(60 + vector_rank), rank 100 when absent from a list;
    * dosage conflict guard: x0.15 when both sides state different strengths;
    * category alignment boost: +0.004 when the candidate's category equals the hint;
    * confidence = min(1, best / (2/61)), capped by an absolute evidence score (see below);
    * confidence < 0.55 -> UNMATCHED.

    RRF is rank-based, so on its own it is *relative*: the best of 20 bad candidates still ranks
    first in both lists and scores 1.0 ("MOBILE PHONE RECHARGE" -> "AC Gas Refrigerant
    Recharge"). The evidence cap requires the winner to be genuinely similar, in absolute terms,
    in at least one retriever. Both maps are linear and clamped to [0, 1]:
        vector:  cosine similarity 0.60 -> 0.0 ... 0.80 -> 1.0
        lexical: trigram similarity 0.12 -> 0.0 ... 0.60 -> 1.0
    The bounds were calibrated against BAAI/bge-small-en-v1.5 on the seeded catalogue: true
    matches score >= 0.74 cosine, unrelated items <= 0.65.

Pack-size normalisation
    For single-unit items (TAB, CAP, VIAL, UNIT) a stated pack ("(1X10)", "10'S") scales the
    ceiling: effective_ceiling_price = ceiling_price x multiplier, quantised to 0.01 HALF_UP.

All scoring arithmetic uses `Decimal`. Similarities are cast to NUMERIC in SQL, so no float
leaves the database except inside the embedding vector itself.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import ColumnElement, Numeric, cast, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.forensics import MatchMethod, ReferenceItem
from app.schemas.contracts import RawExtractedItem, ReferenceItemOut, ResolvedLineItem
from app.services.embeddings import EmbeddingService, get_embedding_service
from app.services.text_normalizer import (
    MATCH_KEY_SQL_PATTERN,
    clean_description,
    dosages_conflict,
    expand_domain_abbreviations,
    extract_dosage_tokens,
    extract_pack_multiplier,
    normalize_match_key,
)

# --------------------------------------------------------------------------------------
# Tunables (all Decimal)
# --------------------------------------------------------------------------------------

RRF_K: Final = 60
MISSING_RANK: Final = 100
CANDIDATE_LIMIT: Final = 20
LEXICAL_MIN_SIMILARITY: Final = Decimal("0.12")
DOSAGE_CONFLICT_PENALTY: Final = Decimal("0.15")
CATEGORY_BOOST: Final = Decimal("0.004")
MAX_RRF: Final = Decimal(2) / Decimal(RRF_K + 1)
CONFIDENCE_THRESHOLD: Final = Decimal("0.55")

VECTOR_EVIDENCE_FLOOR: Final = Decimal("0.60")
VECTOR_EVIDENCE_FULL: Final = Decimal("0.80")
LEXICAL_EVIDENCE_FLOOR: Final = LEXICAL_MIN_SIMILARITY
LEXICAL_EVIDENCE_FULL: Final = Decimal("0.60")

SINGLE_UNIT_UOMS: Final = frozenset({"TAB", "CAP", "VIAL", "UNIT"})

_ONE: Final = Decimal(1)
_ZERO: Final = Decimal(0)
_CONFIDENCE_QUANTUM: Final = Decimal("0.0001")
_MONEY_QUANTUM: Final = Decimal("0.01")
_EXACT_CONFIDENCE: Final = Decimal("1.0000")


# --------------------------------------------------------------------------------------
# Value objects
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PreparedQuery:
    raw: str
    cleaned: str
    expanded: str
    match_keys: frozenset[str]
    dosages: frozenset[str]
    pack_multiplier: int

    @property
    def embedding_text(self) -> str:
        return self.expanded or self.cleaned or self.raw

    @property
    def searchable(self) -> bool:
        return bool(self.expanded or self.cleaned)


@dataclass(slots=True)
class Candidate:
    reference: ReferenceItem
    lexical_rank: int | None = None
    vector_rank: int | None = None
    lexical_similarity: Decimal | None = None
    vector_similarity: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    candidate: Candidate
    rrf: Decimal
    score: Decimal
    dosage_conflict: bool
    category_boosted: bool
    evidence: Decimal

    @property
    def reference(self) -> ReferenceItem:
        return self.candidate.reference


@dataclass(frozen=True, slots=True)
class HybridOutcome:
    best: ScoredCandidate | None
    confidence: Decimal
    ranked: list[ScoredCandidate] = field(default_factory=list)


# --------------------------------------------------------------------------------------
# Pure scoring helpers (no I/O; unit-testable)
# --------------------------------------------------------------------------------------


QUERY_MAX_CHARS: Final = 500


def _finite_similarity(value: object) -> Decimal | None:
    """A similarity from SQL as a finite Decimal in [-1, 1], or None (NULL, NaN, garbage).

    pgvector returns NaN for a zero vector; a NaN Decimal raises on every comparison."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None
    if not number.is_finite():
        return None
    return max(Decimal(-1), min(_ONE, number))


def prepare_query(raw_description: str) -> PreparedQuery:
    raw_description = (raw_description or "")[:QUERY_MAX_CHARS]
    cleaned = clean_description(raw_description)
    expanded = expand_domain_abbreviations(raw_description)
    keys = {normalize_match_key(s) for s in (raw_description, cleaned, expanded)}
    keys.discard("")
    return PreparedQuery(
        raw=raw_description,
        cleaned=cleaned,
        expanded=expanded,
        match_keys=frozenset(keys),
        dosages=frozenset(extract_dosage_tokens(raw_description)),
        pack_multiplier=extract_pack_multiplier(raw_description),
    )


def _clamp_unit(value: Decimal) -> Decimal:
    return min(_ONE, max(_ZERO, value))


def _linear(value: Decimal | None, floor: Decimal, full: Decimal) -> Decimal:
    if value is None:
        return _ZERO
    return _clamp_unit((value - floor) / (full - floor))


def evidence_score(candidate: Candidate) -> Decimal:
    """Absolute similarity evidence in [0, 1]: the stronger of the two retrievers."""
    return max(
        _linear(candidate.vector_similarity, VECTOR_EVIDENCE_FLOOR, VECTOR_EVIDENCE_FULL),
        _linear(candidate.lexical_similarity, LEXICAL_EVIDENCE_FLOOR, LEXICAL_EVIDENCE_FULL),
    )


def rrf_score(lexical_rank: int | None, vector_rank: int | None) -> Decimal:
    lex = lexical_rank if lexical_rank is not None else MISSING_RANK
    vec = vector_rank if vector_rank is not None else MISSING_RANK
    return _ONE / Decimal(RRF_K + lex) + _ONE / Decimal(RRF_K + vec)


def score_candidates(
    candidates: Sequence[Candidate],
    query_dosages: frozenset[str] | set[str],
    category_hint: str | None = None,
) -> list[ScoredCandidate]:
    """Fuse, guard and boost candidates. Sorted best first; ties broken by sku_code."""
    hint = category_hint.strip().upper() if category_hint else None
    scored: list[ScoredCandidate] = []
    for cand in candidates:
        rrf = rrf_score(cand.lexical_rank, cand.vector_rank)
        score = rrf
        conflict = dosages_conflict(
            set(query_dosages), extract_dosage_tokens(cand.reference.canonical_name)
        )
        if conflict:
            score *= DOSAGE_CONFLICT_PENALTY
        boosted = hint is not None and cand.reference.category == hint
        if boosted:
            score += CATEGORY_BOOST
        scored.append(
            ScoredCandidate(
                candidate=cand,
                rrf=rrf,
                score=score,
                dosage_conflict=conflict,
                category_boosted=boosted,
                evidence=evidence_score(cand),
            )
        )
    scored.sort(key=lambda s: (-s.score, s.reference.sku_code))
    return scored


def confidence_for(best: ScoredCandidate | None) -> Decimal:
    if best is None:
        return _ZERO.quantize(_CONFIDENCE_QUANTUM)
    rrf_confidence = min(_ONE, best.score / MAX_RRF)
    if best.dosage_conflict:
        # A strength conflict is disqualifying evidence, whatever the similarity.
        evidence = min(best.evidence, DOSAGE_CONFLICT_PENALTY)
    else:
        evidence = best.evidence
    return min(rrf_confidence, evidence).quantize(_CONFIDENCE_QUANTUM, rounding=ROUND_HALF_UP)


def effective_ceiling(reference: ReferenceItem, pack_multiplier: int) -> Decimal:
    ceiling = Decimal(reference.ceiling_price)
    if reference.unit_of_measure in SINGLE_UNIT_UOMS and pack_multiplier > 1:
        ceiling = ceiling * Decimal(pack_multiplier)
    return ceiling.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------------------


def _match_key_sql(column: ColumnElement[str]) -> ColumnElement[str]:
    return func.btrim(func.regexp_replace(func.lower(column), MATCH_KEY_SQL_PATTERN, " ", "g"))


class EntityResolver:
    """Resolves raw extracted lines against `reference_items`.

    One instance can be shared across requests; it holds no per-request state. Pass the
    caller's `AsyncSession` to each call. Queries on one session run sequentially.
    """

    def __init__(
        self,
        embedder: EmbeddingService | None = None,
        *,
        confidence_threshold: Decimal = CONFIDENCE_THRESHOLD,
        candidate_limit: int = CANDIDATE_LIMIT,
    ) -> None:
        self._embedder = embedder
        self.confidence_threshold = confidence_threshold
        self.candidate_limit = candidate_limit

    @property
    def embedder(self) -> EmbeddingService:
        if self._embedder is None:
            self._embedder = get_embedding_service()
        return self._embedder

    # ---------------------------------------------------------------- public API

    async def resolve_item(
        self, db: AsyncSession, item: RawExtractedItem, category_hint: str | None = None
    ) -> ResolvedLineItem:
        return (await self.resolve_batch(db, [item], category_hint=category_hint))[0]

    async def resolve_batch(
        self,
        db: AsyncSession,
        items: Sequence[RawExtractedItem],
        category_hint: str | None = None,
    ) -> list[ResolvedLineItem]:
        """Resolve many lines. Tier 1 runs first; survivors are embedded in one batch."""
        prepared = [prepare_query(item.raw_description) for item in items]
        results: list[ResolvedLineItem | None] = [None] * len(items)

        pending: list[int] = []
        for i, (item, query) in enumerate(zip(items, prepared, strict=True)):
            if not query.searchable:
                results[i] = self._unmatched(item, _ZERO)
                continue
            exact = await self._exact_lookup(db, query, category_hint)
            if exact is not None:
                reference, method = exact
                results[i] = self._matched(item, query, reference, method, _EXACT_CONFIDENCE)
            else:
                pending.append(i)

        if pending:
            vectors = await self.embedder.aembed_texts(
                [prepared[i].embedding_text for i in pending]
            )
            for i, vector in zip(pending, vectors, strict=True):
                outcome = await self._hybrid_search(db, prepared[i], vector, category_hint)
                results[i] = self._from_outcome(items[i], prepared[i], outcome)

        return [r for r in results if r is not None]

    async def explain(
        self, db: AsyncSession, raw_description: str, category_hint: str | None = None
    ) -> HybridOutcome:
        """Run Tier 2 only and return every scored candidate (for audits and debugging)."""
        query = prepare_query(raw_description)
        if not query.searchable:
            return HybridOutcome(best=None, confidence=confidence_for(None))
        vector = await self.embedder.aembed_text(query.embedding_text)
        return await self._hybrid_search(db, query, vector, category_hint)

    # ---------------------------------------------------------------- tier 1

    async def _exact_lookup(
        self, db: AsyncSession, query: PreparedQuery, category_hint: str | None
    ) -> tuple[ReferenceItem, MatchMethod] | None:
        keys = sorted(query.match_keys)
        sku_key = query.raw.strip().lower()
        alias_elem = func.jsonb_array_elements_text(ReferenceItem.aliases).table_valued(
            "value"
        ).alias("alias_elem")
        alias_hit = exists(
            select(literal(1))
            .select_from(alias_elem)
            .where(_match_key_sql(alias_elem.c.value).in_(keys))
        )
        stmt = (
            select(ReferenceItem)
            .where(
                or_(
                    func.lower(ReferenceItem.sku_code) == sku_key,
                    _match_key_sql(ReferenceItem.canonical_name).in_(keys),
                    ReferenceItem.aliases.contains([query.raw.strip().title()]),
                    alias_hit,
                )
            )
            .order_by(ReferenceItem.sku_code)
        )
        rows = list((await db.scalars(stmt)).all())
        if not rows:
            return None

        # Precedence: SKU code, then canonical name, then alias. Discard strength conflicts.
        ranked: list[tuple[int, ReferenceItem, MatchMethod]] = []
        for ref in rows:
            if dosages_conflict(set(query.dosages), extract_dosage_tokens(ref.canonical_name)):
                continue
            if ref.sku_code.lower() == sku_key:
                ranked.append((0, ref, MatchMethod.EXACT_SKU))
            elif normalize_match_key(ref.canonical_name) in query.match_keys:
                ranked.append((1, ref, MatchMethod.EXACT_SKU))
            else:
                ranked.append((2, ref, MatchMethod.ALIAS))
        if not ranked:
            return None

        best_precedence = min(p for p, _, _ in ranked)
        best = [(ref, method) for p, ref, method in ranked if p == best_precedence]
        if len(best) > 1 and category_hint:
            hint = category_hint.strip().upper()
            best = [(ref, method) for ref, method in best if ref.category == hint]
        # Ambiguous exact hits (one alias shared by two items) fall through to Tier 2.
        return best[0] if len(best) == 1 else None

    # ---------------------------------------------------------------- tier 2

    async def _hybrid_search(
        self,
        db: AsyncSession,
        query: PreparedQuery,
        vector: list[float],
        category_hint: str | None,
    ) -> HybridOutcome:
        candidates: dict[uuid.UUID, Candidate] = {}

        lexical = [
            (ref, sim)
            for ref, raw in await self._lexical(db, query)
            if (sim := _finite_similarity(raw)) is not None
        ]
        for rank, (ref, similarity) in enumerate(lexical, start=1):
            cand = candidates.setdefault(ref.id, Candidate(reference=ref))
            cand.lexical_rank, cand.lexical_similarity = rank, similarity

        semantic = [
            (ref, sim)
            for ref, raw in await self._semantic(db, vector)
            if (sim := _finite_similarity(raw)) is not None
        ]
        for rank, (ref, similarity) in enumerate(semantic, start=1):
            cand = candidates.setdefault(ref.id, Candidate(reference=ref))
            cand.vector_rank, cand.vector_similarity = rank, similarity

        ranked = score_candidates(list(candidates.values()), query.dosages, category_hint)
        best = ranked[0] if ranked else None
        return HybridOutcome(best=best, confidence=confidence_for(best), ranked=ranked)

    async def _lexical(
        self, db: AsyncSession, query: PreparedQuery
    ) -> list[tuple[ReferenceItem, Decimal]]:
        forms = list(dict.fromkeys(f for f in (query.expanded, query.cleaned) if f))
        alias_elem = func.jsonb_array_elements_text(ReferenceItem.aliases).table_valued(
            "value"
        ).alias("alias_sim")
        best_alias = func.greatest(*(func.similarity(alias_elem.c.value, f) for f in forms))
        alias_similarity = (
            select(func.max(best_alias))
            .select_from(alias_elem)
            .scalar_subquery()
        )
        similarity = func.greatest(
            *(func.similarity(ReferenceItem.canonical_name, f) for f in forms),
            func.coalesce(alias_similarity, literal(0)),
        )
        similarity_num = cast(similarity, Numeric(6, 5))
        stmt = (
            select(ReferenceItem, similarity_num.label("similarity"))
            .where(similarity_num > LEXICAL_MIN_SIMILARITY)
            .order_by(similarity.desc(), ReferenceItem.sku_code)
            .limit(self.candidate_limit)
        )
        return [(row[0], row[1]) for row in (await db.execute(stmt)).all()]

    async def _semantic(
        self, db: AsyncSession, vector: list[float]
    ) -> list[tuple[ReferenceItem, Decimal]]:
        distance = ReferenceItem.embedding.cosine_distance(vector)
        stmt = (
            select(ReferenceItem, cast(1 - distance, Numeric(8, 6)).label("similarity"))
            .where(ReferenceItem.embedding.is_not(None))
            # sku_code breaks exact-distance ties deterministically.
            .order_by(distance, ReferenceItem.sku_code)
            .limit(self.candidate_limit)
        )
        return [(row[0], row[1]) for row in (await db.execute(stmt)).all()]

    # ---------------------------------------------------------------- builders

    def _from_outcome(
        self, item: RawExtractedItem, query: PreparedQuery, outcome: HybridOutcome
    ) -> ResolvedLineItem:
        best = outcome.best
        if best is None or outcome.confidence < self.confidence_threshold:
            return self._unmatched(item, outcome.confidence)
        cand = best.candidate
        lexical_rank = cand.lexical_rank if cand.lexical_rank is not None else MISSING_RANK
        vector_rank = cand.vector_rank if cand.vector_rank is not None else MISSING_RANK
        method = MatchMethod.TRIGRAM if lexical_rank <= vector_rank else MatchMethod.VECTOR
        return self._matched(item, query, best.reference, method, outcome.confidence)

    @staticmethod
    def _base_fields(item: RawExtractedItem) -> dict[str, object]:
        return item.model_dump(
            include={
                "line_number",
                "page_number",
                "raw_description",
                "quantity",
                "unit_price",
                "tax_rate_applied",
                "tax_amount",
                "line_total",
                "bbox",
            }
        )

    def _matched(
        self,
        item: RawExtractedItem,
        query: PreparedQuery,
        reference: ReferenceItem,
        method: MatchMethod,
        confidence: Decimal,
    ) -> ResolvedLineItem:
        return ResolvedLineItem(
            **self._base_fields(item),
            matched_reference_id=reference.id,
            match_method=method,
            match_confidence=confidence,
            reference=ReferenceItemOut.model_validate(reference),
            unit_of_measure=reference.unit_of_measure,
            effective_ceiling_price=effective_ceiling(reference, query.pack_multiplier),
        )

    def _unmatched(self, item: RawExtractedItem, confidence: Decimal) -> ResolvedLineItem:
        return ResolvedLineItem(
            **self._base_fields(item),
            matched_reference_id=None,
            match_method=MatchMethod.UNMATCHED,
            match_confidence=confidence.quantize(_CONFIDENCE_QUANTUM, rounding=ROUND_HALF_UP),
        )
