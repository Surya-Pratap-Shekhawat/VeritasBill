# Veritas Bill: Itemized Bill & Repair Forensics Engine

Veritas Bill audits itemized hospital, pharmacy and auto-repair bills. You upload a PDF or a
photo of a bill. It extracts every line item with its position on the page, matches each line to
a regulated reference price, and flags overcharges, tax-slab violations, duplicates, unbundled
consumables, excess bed-days and arithmetic padding. Every flag comes with a deterministic,
citable explanation, and a dispute notice can be generated from the result.

The core idea: **an LLM never decides whether you were overcharged.** OCR and (optionally)
Claude only turn pixels into structured rows. Every rupee of every finding is recomputed in
`Decimal` arithmetic by a rule engine whose output can be reproduced from database state alone.

---

## What it does

| Capability | Where |
|---|---|
| Upload a PDF / PNG / JPG / WEBP bill; get a `job_id` back immediately | `POST /api/v1/jobs/upload` |
| Live pipeline telemetry (OCR → parsing → resolution → audit) over Server-Sent Events | `GET /api/v1/jobs/{id}/events` |
| Split-pane workstation: page render with bounding boxes beside an audit ledger | `frontend/` |
| Seven deterministic forensic rules with per-line proof | `backend/app/forensics/` |
| One-click live sample cases (hospital, diagnostic, auto) through the real worker | `POST /api/v1/jobs/samples/{preset}` |
| Regulatory-cited dispute notice (copy / download as Markdown) | `GET /api/v1/jobs/{id}/dispute-letter` |
| Price-schedule explorer and live hybrid-resolver debugger ("RRF Lab") | `/api/v1/reference/*` |
| Reproducible 30-document benchmark harness | `backend/eval/run_benchmark.py` |

### The seven rules

| Rule | Fires when | Fair value used |
|---|---|---|
| `PRICE_CEILING_EXCEEDED` | Unit price is above the NPPA / CGHS / OEM ceiling (scaled to the billed pack) | ceiling × quantity |
| `TAX_SLAB_VIOLATION` | GST rate differs from the item's statutory slab (e.g. 18% on an exempt diagnostic test) | line at the correct rate |
| `ARITHMETIC_MISMATCH` | `qty × rate (+ tax)` does not equal the printed line total | recomputed line |
| `DUPLICATE_CHARGE` | The same test, procedure or labour item is billed twice, even under a different name | 0 for the repeat |
| `UNBUNDLED_CONSUMABLE` | Routine consumables (gloves, syringes, gauze) are billed separately during a stay or procedure | 0 |
| `DURATION_ANOMALY` | Bed-days billed exceed the admission period | ceiling × admitted days |
| `GRAND_TOTAL_MISMATCH` | The printed grand total exceeds the sum of the lines | sum of lines |

---

## Architecture

```
                     ┌──────────────────────────────────────────────────────────────┐
  Browser            │  Next.js 15 workstation  (App Router · TS strict · Tailwind 4)│
  :3000  ───────────▶│  Audit Workstation │ Price Schedule & RRF Lab │ ⌘K palette    │
                     └──────────────┬───────────────────────────────▲────────────────┘
                                    │ /api/* rewrite (same origin)  │ SSE progress
                                    ▼                               │
                     ┌──────────────────────────────────────────────┴───────────────┐
                     │  FastAPI  (app/api)                                           │
                     │  upload → sha256 dedupe → audit_jobs row → enqueue → 202      │
                     │  reports · page renders · dispute letter · reference lab      │
                     └───────┬──────────────────────────────────────┬────────────────┘
                             │ ARQ job                              │ SQL
                             ▼                                      ▼
                     ┌───────────────┐   progress pub/sub   ┌─────────────────────────┐
                     │  Redis 7      │◀────────────────────▶│ PostgreSQL 16           │
                     └───────┬───────┘                      │  + pgvector + pg_trgm   │
                             │                              │  reference_items        │
                             ▼                              │  audit_jobs / line_items│
  ┌──────────────────────────────────────────────────────┐  │  rule_findings          │
  │  ARQ worker  (app/worker/tasks.py)                    │  └────────────▲────────────┘
  │                                                       │               │
  │  1 OCR        PDF text layer, or RapidOCR on scans    │               │
  │               (deskew, word re-spacing, bboxes)       │               │
  │  2 Structure  deterministic row parser — or Claude    │──── writes ───┘
  │               via forced tool call (text only)        │
  │  3 Resolve    Tier 1 exact SKU / alias                │
  │               Tier 2 RRF(pg_trgm, pgvector) + dosage  │
  │               guards; abstains below 0.55             │
  │  4 Audit      7 deterministic rules, Decimal only     │
  └──────────────────────────────────────────────────────┘
```

---

## Key engineering decisions

**1. Deterministic core.** LLMs and OCR have two jobs only: extract structured line items with
bounding boxes, and help pick which catalogue item a messy description refers to. Every
comparison, sum and verdict lives in `app/forensics/` as plain Python over `Decimal`. A finding
can therefore be replayed and explained line by line. That matters because each finding becomes
a written claim against a hospital or a garage.

**2. Hybrid entity resolution with reciprocal-rank fusion.** Bills say `INJ PANTOP 40 IV`. The
catalogue says `Pantoprazole 40mg Injection`. The resolver works in three steps:
- **Tier 1** resolves exact SKUs and curated aliases.
- **Tier 2** runs two independent retrievers: `pg_trgm` trigram similarity, which is good at
  abbreviations and typos, and `pgvector` cosine similarity over `bge-small` embeddings, which is
  good at synonyms. Their rankings are fused with RRF (`Σ 1/(60 + rank)`).
- **Guards** then apply. A dosage-conflict penalty (×0.15) keeps `40mg` from matching `20mg`, an optional
  category hint is applied, and the resolver abstains below 0.55 confidence. An unmatched line is
  never priced.

The RRF Lab tab shows every intermediate value: the cleaned and expanded query, dosage tokens,
pack multiplier, per-retriever ranks and the fused scores.

**3. Financial precision.** Money is `decimal.Decimal` in Python, `Numeric(12,2)` in PostgreSQL
and a string on the wire. In the browser it is formatted with `BigInt` and is never a JavaScript
`number`. Rounding is `ROUND_HALF_UP` to `0.01`. Dirty OCR numbers (`"₹1,250.50"`,
`"Rs. 400/-"`) are cleaned in one place: the Pydantic validators in `app/schemas/contracts.py`.

**4. Async pipeline with honest progress.** An upload returns `202` and a `job_id` within
milliseconds. The worker publishes each stage to Redis, and the API relays the stages to the
browser over SSE. If a stream stalls, the client falls back to polling. Identical files are
de-duplicated by SHA-256 unless you force a re-audit.

**5. Dispute notices without hallucinated numbers.** `app/services/dispute_generator.py` builds
the notice deterministically from the audit report: a facts table, the itemised discrepancies
(billed vs. verified fair vs. overcharge), the engine's own explanation for each line, and the
regulatory sources (NPPA DPCO, CGHS, OEM schedule). An optional `?polish=true` lets Claude
reword the summary paragraph only. A rewrite is accepted only if it keeps every number of the
original exactly; otherwise the deterministic text is used.

---

## Quickstart (Docker, one command)

```bash
cp .env.example .env          # optional: defaults work as-is
docker compose up -d --build
```

Open **http://localhost:3000** and click any card under *Run Live Sample Forensic Case*.

| Service | Image | What it does |
|---|---|---|
| `db` | `pgvector/pgvector:pg16` | PostgreSQL with pgvector and pg_trgm |
| `redis` | `redis:7-alpine` | ARQ queue and progress pub/sub |
| `api` | `backend/Dockerfile` | `alembic upgrade head` → seed catalogue (idempotent) → uvicorn on :8000 |
| `worker` | same image | `arq app.worker.tasks.WorkerSettings` (OCR, resolution, audit) |
| `web` | `frontend/Dockerfile` | Next.js production server on :3000, proxying `/api/*` to `api` |

The backend image pre-fetches the RapidOCR and embedding models at build time, so the first
audit does not download anything. Host ports can be changed with `POSTGRES_PORT`, `REDIS_PORT`,
`API_PORT` and `WEB_PORT`. Set `ANTHROPIC_API_KEY` to switch extraction from the deterministic
row parser to Claude; verdicts are computed the same way either way.

### Local development

```bash
docker compose up -d db redis                       # infrastructure only

cd backend
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
alembic upgrade head
python -m app.scripts.seed_reference_data
uvicorn app.main:app --reload --port 8000           # terminal 1
arq app.worker.tasks.WorkerSettings                 # terminal 2

cd ../frontend
npm install
npm run dev                                         # http://localhost:3000
```

Tests and lint: `pytest` and `ruff check .` from `backend/`. Tests marked `live_db` skip when
PostgreSQL is unreachable. Frontend: `npm run typecheck` and `npm run build`.

---

## Benchmark

`python -m eval.run_benchmark` (from `backend/`, with the database seeded) generates 30 bills
from a fixed seed. It runs each one through the same pipeline as the worker (text/OCR extraction
→ structuring → resolver → rule engine) and scores the result against the ground truth it
planted. Results are written to `backend/eval/benchmark_report.json`.

Corpus:

| Category | Bills | What they contain |
|---|---:|---|
| Clean, compliant | 5 | Fair bills; includes a retail-gloves trap and an out-of-catalogue fee |
| NPPA price-ceiling overcharges | 6 | Ceiling breaches, including pack-size scaling and arithmetic inflation |
| Disguised duplicates | 5 | Same test under another name; includes a legitimate re-dispense |
| Unbundled consumables | 5 | Gloves and syringes during a stay; implants that must **not** be flagged |
| Tax-slab and duration anomalies | 5 | Wrong GST slab; bed-days beyond admission |
| Rotated scans | 4 | 5° rotated, 150-DPI JPEG photos through OCR; one padded grand total |

Latest run (deterministic extraction, no LLM):

| Metric | Precision | Recall | F1 |
|---|---:|---:|---:|
| Line-item extraction | 1.0000 | 1.0000 | 1.0000 (145/145 lines) |
| Forensic rule detection | 1.0000 | 1.0000 | 1.0000 (46/46 findings) |

| Metric | Value |
|---|---:|
| Entity resolution, top-1 SKU accuracy | 97.93% (142/145) |
| Resolver tier used | exact SKU 26 · alias 61 · trigram 54 · vector 3 · unmatched 1 (correct abstention) |
| End-to-end latency p50 | 50 ms |
| End-to-end latency p95 | 2,728 ms (the rotated scans, which run OCR) |

**How to read these numbers.**
- The corpus is synthetic and generated by the same project, so these results are
  in-distribution: they show the pipeline is internally consistent and regression-free, not that
  it will hit these numbers on arbitrary real bills.
- Roughly 40% of the names are free-form shorthand that is absent from the catalogue, so the
  fuzzy tier is genuinely exercised. Real bills are messier.
- The three resolver misses are real. `Ward Room Rent per day` resolves to the private-room SKU
  instead of the general ward, which would understate a ward overcharge. They are kept in the
  report rather than tuned away.

---

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/health` | Database, Redis and extraction-mode status |
| `POST` | `/api/v1/jobs/upload` | Multipart upload → `202 {job_id}` (or `200` for an identical cached file) |
| `POST` | `/api/v1/jobs/samples/{preset}` | `hospital` · `diagnostic` · `auto`: render a sample bill and queue it → `202` |
| `GET` | `/api/v1/jobs` | 25 most recent cases |
| `GET` | `/api/v1/jobs/{id}` | Full audit report (line items, findings, verdicts, totals) |
| `GET` | `/api/v1/jobs/{id}/events` | SSE progress stream |
| `GET` | `/api/v1/jobs/{id}/dispute-letter` | Dispute notice (`400` until the audit is `COMPLETED`; `?polish=true` optional) |
| `GET` | `/api/v1/jobs/{id}/pages/{n}` | PNG render of page *n* |
| `GET` | `/api/v1/jobs/{id}/file` | Original upload |
| `DELETE` | `/api/v1/jobs/{id}` | Delete a case and its file |
| `GET` | `/api/v1/reference/items` | Price schedule (`?q=`, `?category=`, `?limit=` up to 500) |
| `POST` | `/api/v1/reference/test-match` | Run the hybrid resolver on one raw description and return every intermediate score |

---

## Repository layout

```
backend/
  app/
    api/          routes_jobs.py, routes_reference.py
    core/         settings, async engine/session
    data/         curated reference price catalogue (Decimal ceilings)
    forensics/    rules.py (7 rules), engine.py (rollup)
    models/       SQLAlchemy 2.0 ORM (schema source of truth; Alembic mirrors it)
    schemas/      Pydantic v2 contracts (dirty-number cleaning lives here)
    services/     OCR pipeline, extractor, entity resolver, embeddings,
                  sample_generator.py, dispute_generator.py
    worker/       ARQ task + Redis progress publisher
  alembic/        migrations
  eval/           run_benchmark.py → benchmark_report.json
  tests/
frontend/
  src/app         layout, tokens (globals.css), workstation page
  src/components  TopCommandBar, CaseSidebar, UploadDropzone, PipelineTelemetry,
                  DocumentInspector, AuditKpiStrip, AuditLedgerTable, LineForensicDrawer,
                  DisputeDossierDrawer, ReferenceScheduleView, CommandPalette
  src/lib         typed API client (SSE + polling), BigInt decimal formatting
docker-compose.yml   db · redis · api · worker · web
```

Sample bills are synthetic: every one is stamped *"SAMPLE DOCUMENT - SYNTHETIC DATA GENERATED BY
VERITAS BILL"*, and the vendors, GSTINs and patients are fictional. Reference ceilings are a curated
demonstration catalogue modelled on NPPA / CGHS / OEM schedules. They are not a legal source of
current prices.
