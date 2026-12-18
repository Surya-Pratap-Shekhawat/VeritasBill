"""Import a reference rate schedule from CSV into `reference_items`.

    python -m app.scripts.import_reference_csv schedule.csv [--dry-run]

Rows are parsed by `app.services.dataset_ingestor` (bad rows are listed and skipped, never
imported) and upserted by SKU with the same code path as `seed_reference_data`, embeddings
included. `--dry-run` runs every upsert and rolls back.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from app.scripts.seed_reference_data import count_reference_items, seed_reference_data
from app.services.dataset_ingestor import IngestError, load_reference_csv

REJECTED_SHOWN = 25


async def _main(path: Path, dry_run: bool) -> int:
    try:
        result = load_reference_csv(path)
    except IngestError as exc:
        print(f"Cannot import {path.name}: {exc}", file=sys.stderr)
        return 2

    print(
        f"{path.name}: {len(result.entries)} valid row(s), {len(result.rejected_rows)} "
        f"rejected, {result.blank_rows} blank ({result.encoding}, delimiter "
        f"{result.delimiter!r})."
    )
    for rejected in result.rejected_rows[:REJECTED_SHOWN]:
        print(f"  line {rejected.line}: {rejected.reason}")
    if len(result.rejected_rows) > REJECTED_SHOWN:
        print(f"  ... and {len(result.rejected_rows) - REJECTED_SHOWN} more")
    if not result.entries:
        print("Nothing to import.")
        return 1

    from app.core.database import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as session:
            report = await seed_reference_data(session, result.entries)
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
            total_rows = await count_reference_items(session)
    finally:
        await engine.dispose()

    verb = "Would import" if dry_run else "Imported"
    print(
        f"{verb} {report.total} entries: {report.inserted} inserted, {report.updated} "
        f"updated, {report.unchanged} unchanged. reference_items now holds {total_rows} rows."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.import_reference_csv",
        description="Import a reference rate schedule (CSV) into the catalogue.",
    )
    parser.add_argument("csv_path", type=Path, help="CSV file (UTF-8 or Latin-1, , or ;)")
    parser.add_argument("--dry-run", action="store_true", help="run every upsert, then roll back")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_main(args.csv_path, dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
