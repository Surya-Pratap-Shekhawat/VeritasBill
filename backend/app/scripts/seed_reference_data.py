"""Idempotent seeder for the reference price catalogue.

Usage (from `backend/`):

    python -m app.scripts.seed_reference_data

For each entry in `app.data.reference_catalog.REFERENCE_CATALOG`:
* builds its search string and embeds it with `EmbeddingService` (in batches);
* upserts it with `INSERT ... ON CONFLICT (sku_code) DO UPDATE`.

The `DO UPDATE` only fires when a column actually differs (`IS DISTINCT FROM`), so a re-run
on an unchanged catalogue writes nothing and leaves every `updated_at` alone. Rows in the
database that are not in the catalogue are never deleted: line items may still reference them.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.reference_catalog import REFERENCE_CATALOG, CatalogEntry
from app.models.forensics import ReferenceItem
from app.services.embeddings import EmbeddingService, get_embedding_service

logger = logging.getLogger("veritas.seed")

EMBED_BATCH_SIZE = 32
UPSERT_COLUMNS: tuple[str, ...] = (
    "canonical_name",
    "aliases",
    "category",
    "unit_of_measure",
    "ceiling_price",
    "expected_tax_rate",
    "regulatory_source",
    "is_bundled_item",
    "embedding",
)


@dataclass(frozen=True, slots=True)
class SeedReport:
    total: int
    inserted: int
    updated: int

    @property
    def unchanged(self) -> int:
        return self.total - self.inserted - self.updated


def _row(entry: CatalogEntry, embedding: list[float]) -> dict[str, object]:
    return {
        "sku_code": entry.sku_code,
        "canonical_name": entry.canonical_name,
        "aliases": list(entry.aliases),
        "category": entry.category.value,
        "unit_of_measure": entry.unit_of_measure.value,
        "ceiling_price": entry.ceiling_price,
        "expected_tax_rate": entry.expected_tax_rate,
        "regulatory_source": entry.regulatory_source,
        "is_bundled_item": entry.is_bundled_item,
        "embedding": embedding,
    }


async def seed_reference_data(
    session: AsyncSession,
    entries: Sequence[CatalogEntry] = REFERENCE_CATALOG,
    *,
    embedder: EmbeddingService | None = None,
    batch_size: int = EMBED_BATCH_SIZE,
) -> SeedReport:
    """Upsert `entries` into `reference_items`. The caller owns the transaction (commit)."""
    if not entries:
        return SeedReport(total=0, inserted=0, updated=0)
    embedder = embedder or get_embedding_service()

    inserted = updated = 0
    for start in range(0, len(entries), batch_size):
        batch = list(entries[start : start + batch_size])
        vectors = await embedder.aembed_texts([e.search_text for e in batch])
        rows = [_row(entry, vec) for entry, vec in zip(batch, vectors, strict=True)]

        stmt = insert(ReferenceItem).values(rows)
        excluded = stmt.excluded
        table = ReferenceItem.__table__
        stmt = stmt.on_conflict_do_update(
            index_elements=[table.c.sku_code],
            set_={col: excluded[col] for col in UPSERT_COLUMNS},
            where=or_(*(table.c[col].is_distinct_from(excluded[col]) for col in UPSERT_COLUMNS)),
        ).returning(
            table.c.sku_code,
            # xmax = 0 only for a freshly inserted tuple; an updated one carries the updater's xid.
            (literal_column("xmax") == 0).label("was_inserted"),
        )
        result = await session.execute(stmt)
        for _sku, was_inserted in result.all():
            if was_inserted:
                inserted += 1
            else:
                updated += 1

    report = SeedReport(total=len(entries), inserted=inserted, updated=updated)
    logger.info(
        "reference catalogue seeded: %d entries (%d inserted, %d updated, %d unchanged)",
        report.total, report.inserted, report.updated, report.unchanged,
    )
    return report


async def count_reference_items(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(ReferenceItem)) or 0)


async def _main(dry_run: bool) -> int:
    from app.core.database import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as session:
            report = await seed_reference_data(session)
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
            total_rows = await count_reference_items(session)
    finally:
        await engine.dispose()

    verb = "Would seed" if dry_run else "Seeded"
    print(
        f"{verb} {report.total} catalogue entries: {report.inserted} inserted, "
        f"{report.updated} updated, {report.unchanged} unchanged. "
        f"reference_items now holds {total_rows} rows."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.seed_reference_data",
        description="Embed and upsert the Veritas Bill reference price catalogue.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="run every upsert, then roll back"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_main(dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
