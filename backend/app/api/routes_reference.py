"""`/api/v1/reference`: browse the reference price schedule and probe the hybrid resolver.

* `GET /items` lists catalogue rows, filtered by a free-text query and/or category.
* `POST /test-match` resolves one raw bill description exactly as the worker would and
  shows how: the cleaned and expanded query, dosage tokens, pack multiplier, the top match
  (with its pack-scaled ceiling) and the Tier-2 RRF candidate ranking.

Read-only. The resolver only identifies items; no price comparison happens here.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.forensics import ItemCategory, ReferenceItem
from app.schemas.contracts import (
    RawExtractedItem,
    ReferenceItemOut,
    ReferenceMatchRequest,
    ReferenceMatchResponse,
    ResolverCandidateOut,
    sanitize_text,
)
from app.services.entity_resolver import EntityResolver, prepare_query

router = APIRouter(prefix="/api/v1/reference", tags=["reference"])

DbSession = Annotated[AsyncSession, Depends(get_db)]

DEFAULT_LIMIT: Final = 100
MAX_LIMIT: Final = 500
CANDIDATES_SHOWN: Final = 6
_SCORE_QUANTUM: Final = Decimal("0.000001")

_resolver = EntityResolver()


def get_resolver() -> EntityResolver:
    return _resolver


def _like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _score(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(_SCORE_QUANTUM, rounding=ROUND_HALF_UP)


@router.get("/items", response_model=list[ReferenceItemOut])
async def list_reference_items(
    db: DbSession,
    q: Annotated[str | None, Query(max_length=200, description="SKU, name or alias")] = None,
    category: Annotated[ItemCategory | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> list[ReferenceItemOut]:
    stmt = select(ReferenceItem)
    if category is not None:
        stmt = stmt.where(ReferenceItem.category == category.value)
    if q and q.strip():
        pattern = _like_pattern(q.strip())
        stmt = stmt.where(
            or_(
                ReferenceItem.sku_code.ilike(pattern, escape="\\"),
                ReferenceItem.canonical_name.ilike(pattern, escape="\\"),
                cast(ReferenceItem.aliases, String).ilike(pattern, escape="\\"),
                ReferenceItem.regulatory_source.ilike(pattern, escape="\\"),
            )
        )
    stmt = stmt.order_by(ReferenceItem.category, ReferenceItem.sku_code).limit(limit)
    rows = await db.scalars(stmt)
    return [ReferenceItemOut.model_validate(row) for row in rows]


@router.post("/test-match", response_model=ReferenceMatchResponse)
async def test_match(
    body: ReferenceMatchRequest,
    db: DbSession,
    resolver: Annotated[EntityResolver, Depends(get_resolver)],
) -> ReferenceMatchResponse:
    raw = sanitize_text(body.raw_description, 500) or ""
    if not re.search(r"[^\W_]", raw):
        raise HTTPException(
            status_code=400,
            detail="Enter a bill line description containing letters or numbers.",
        )
    hint = body.category_hint.value if body.category_hint is not None else None
    query = prepare_query(raw)

    # A probe line: quantity 1 at no price. Only identification is exercised.
    probe = RawExtractedItem(
        line_number=1, raw_description=raw, quantity="1", unit_price="0", line_total="0"
    )
    match = await resolver.resolve_item(db, probe, category_hint=hint)
    outcome = await resolver.explain(db, raw, category_hint=hint)

    candidates = [
        ResolverCandidateOut(
            rank=rank,
            sku_code=scored.reference.sku_code,
            canonical_name=scored.reference.canonical_name,
            category=scored.reference.category,
            unit_of_measure=scored.reference.unit_of_measure,
            lexical_rank=scored.candidate.lexical_rank,
            vector_rank=scored.candidate.vector_rank,
            lexical_similarity=_score(scored.candidate.lexical_similarity),
            vector_similarity=_score(scored.candidate.vector_similarity),
            rrf_score=_score(scored.rrf) or Decimal(0),
            fused_score=_score(scored.score) or Decimal(0),
            evidence=_score(scored.evidence) or Decimal(0),
            dosage_conflict=scored.dosage_conflict,
            category_boosted=scored.category_boosted,
        )
        for rank, scored in enumerate(outcome.ranked[:CANDIDATES_SHOWN], start=1)
    ]
    return ReferenceMatchResponse(
        raw_description=raw,
        cleaned_query=query.cleaned,
        expanded_query=query.expanded,
        dosage_tokens=sorted(query.dosages),
        pack_multiplier=max(1, query.pack_multiplier),
        match=match,
        confidence_threshold=resolver.confidence_threshold,
        candidates=candidates,
    )
