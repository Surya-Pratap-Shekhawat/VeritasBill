# Veritas Bill — Itemized Bill & Repair Forensics Engine

Veritas Bill audits itemized hospital, pharmacy and auto-repair bills. It extracts every line item,
resolves it against a regulated reference catalogue, and flags overcharges, tax anomalies,
duplicates and unbundled charges. Every flag comes with a deterministic, citable explanation.

## Permanent Architectural Invariants

These rules are non-negotiable. Any change that violates one is a bug, even if the tests pass.

### 1. Deterministic Core
- LLMs **never** do arithmetic, compare prices or decide whether something is an overcharge.
- LLMs and OCR have only two jobs:
  1. Extract structured line items, with bounding boxes, into `app.schemas.contracts.DocumentExtractionResult`.
  2. Help resolve entity candidates (pick which reference item a raw description most likely is).
- All overcharge, tax, duplicate, unbundling and arithmetic checks live in deterministic Python/SQL
  modules under `backend/app/forensics/`. Each finding must be reproducible from database state alone.

### 2. Async Pipeline
- File uploads return a `job_id` immediately through FastAPI. The HTTP request never waits for OCR or analysis.
- Background work is queued in Redis and run by ARQ workers.
- Progress (`audit_jobs.status` / `audit_jobs.current_stage`) is streamed to clients with Server-Sent Events (SSE).

### 3. Financial Precision
- Money is always `decimal.Decimal` in Python and `Numeric(12, 2)` in PostgreSQL. **Never `float`.**
- Quantities are `Numeric(10, 3)`, tax rates are `Numeric(5, 2)`, and match confidences are `Numeric(5, 4)`.
- Money rounds with `ROUND_HALF_UP` to `0.01`, and quantities round to `0.001`.
- Dirty OCR numbers (`"₹1,250.50"`, `"Rs. 400/-"`, `"N/A"`) are only cleaned by the validators in
  `app/schemas/contracts.py`. Never call `float()` on money anywhere.
- The only floats allowed are bounding-box page coordinates (normalised `[0.0, 1.0]`) and embedding vectors.

### 4. Frontend Mandate ("Zero AI Slop")
- Stack: Next.js 15 (App Router), TypeScript `strict`, Tailwind CSS v4, shadcn/ui, TanStack Table,
  `react-pdf`, Lucide Icons, Motion.
- Look: a quiet, monochrome dark-mode financial workstation. All tokens are CSS variables in `globals.css`.
  - Surfaces: chrome `#0D0D0F` (top bar, sidebar, status bar, toolbars), canvas `#111113`, surface `#161619`
    (cards, drawers, dialogs), recessed `#0A0A0C` (inputs, document stage), hover `#1C1C20`, selected `#222227`.
  - Borders are white at 7% / 10% / 18% opacity (subtle / default / strong). Radius 4, 6 or 8px.
  - Text `#EDEDEF` / `#A1A1AA` / `#71717A`. The primary button is `#EDEDEF` with `#0D0D0F` text.
  - Type scale: title 20px, headers and body 13px, captions 12px, micro 11px (never smaller).
  - Shadows only on floating docks, dialogs and the document sheet. Motion is 120–160ms and only under
    `prefers-reduced-motion: no-preference`.
  - Print: `@media print` hides the app and prints only the dispute notice (`.print-root`, portalled by
    DisputeDossierDrawer) black on white, with real table borders.
- **Forbidden:** gradients, glassmorphism or backdrop blur, glows, dot or grid backgrounds, marketing hero
  sections, kicker pills, decorative bloat.
- Plain English in the UI. Technical terms (`pg_trgm`, `pgvector`, RRF, SHA-256, ROUND_HALF_UP, "deterministic")
  appear only in the How It Works "Architecture" tab and in Match Tester tooltips.
- Type: Geist Sans for UI text. Geist Mono with `tabular-nums` (the `num` utility) for **every** number.
- Color is reserved for audit status only (each has a 10% soft background and a 25% border):
  - Critical `#E5484D`: overcharge
  - Warning `#E5A00D`: warning / tax anomaly
  - Verified `#30A46C`: verified fair
  - Neutral `#71717A`: not in any rate schedule

## Repository Layout

```
veritas-bill/
├── CLAUDE.md
├── README.md
├── docker-compose.yml          # db (pgvector, pg16) · redis · api · worker · web
├── .env / .env.example
└── backend/
    ├── pyproject.toml
    ├── alembic.ini
    ├── alembic/                # async migrations (env.py reads settings.DATABASE_URL)
    ├── app/
    │   ├── core/               # settings, async engine/session
    │   ├── models/             # SQLAlchemy 2.0 ORM (single source of truth for schema)
    │   ├── schemas/            # Pydantic v2 data contracts (dirty-data-resilient)
    │   ├── services/           # embeddings, normaliser, entity resolver, OCR pipeline,
    │   │                       #   Claude/deterministic extractor, report builder,
    │   │                       #   sample_generator (3 synthetic multi-violation PDFs),
    │   │                       #   dispute_generator (deterministic dispute notice),
    │   │                       #   dataset_ingestor (reference-schedule CSV parser)
    │   ├── data/               # curated reference price catalogue (Decimal ceilings)
    │   ├── scripts/            # CLI entry points (seed_reference_data, import_reference_csv)
    │   ├── forensics/          # deterministic rule engine: rules.py (7 rules) + engine.py (rollup)
    │   ├── api/                # FastAPI routes: /api/v1/jobs (upload, samples, report, SSE, pages,
    │   │                       #   file, dispute-letter, retry) and /api/v1/reference (items, test-match)
    │   ├── worker/             # ARQ task (process_audit_job) + Redis progress publisher
    │   └── main.py             # FastAPI app (lifespan opens the ARQ pool)
    ├── eval/                   # run_benchmark.py: 30-bill synthetic benchmark -> benchmark_report.json
    └── tests/
└── frontend/                   # Next.js 15 forensic workstation (App Router, Tailwind v4)
    ├── next.config.ts          # rewrites /api/* -> BACKEND_URL (default http://127.0.0.1:8000)
    └── src/
        ├── app/                # layout (Geist fonts), globals.css (tokens), page.tsx (shell)
        ├── components/         # TopCommandBar, CaseSidebar (History), UploadDropzone (New Audit screen),
        │                       #   PipelineTelemetry, DocumentInspector, AuditKpiStrip, AuditLedgerTable,
        │                       #   LineForensicDrawer, DisputeDossierDrawer, ReferenceScheduleView (Rate
        │                       #   Schedules: Catalog + Match Tester), CommandPalette, StatusBar (service
        │                       #   health), HowItWorksModal ("?": Overview / Shortcuts / Architecture)
        ├── lib/                # api.ts (typed client + SSE/poll), format.ts (BigInt decimals), ledger.ts,
        │                       #   samples.ts (sample invoices), markdown.ts (dispute notice renderer)
        └── types/forensics.ts  # mirrors app/schemas/contracts.py field for field
```

## Commands

```bash
# Full stack in Docker (from repo root): http://localhost:3000
docker compose up -d --build

# Infrastructure only, for local development (from repo root)
docker compose up -d db redis

# Backend setup (from backend/)
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e .

# Migrations (from backend/, or from root with: alembic -c backend/alembic.ini upgrade head)
alembic upgrade head

# Seed the reference catalogue (from backend/; idempotent, safe to re-run)
python -m app.scripts.seed_reference_data

# Tests and lint (from backend/; tests marked live_db skip if PostgreSQL is unreachable)
pytest
ruff check .

# Run the API and the worker (from backend/, each in its own terminal)
uvicorn app.main:app --reload --port 8000
arq app.worker.tasks.WorkerSettings

# Import a reference rate schedule from CSV (from backend/; UTF-8/Latin-1, `,` or `;`;
# bad rows are listed and skipped). Upserts by SKU like the seed.
python -m app.scripts.import_reference_csv schedule.csv [--dry-run]

# Benchmark (from backend/; needs the seeded database). Writes eval/benchmark_report.json
python -m eval.run_benchmark                    # --extractor deterministic|claude|auto, --seed N
```

- The dispute letter's optional `?polish=true` lets Claude reword the summary paragraph only;
  `dispute_generator.numbers_preserved` rejects any rewrite whose numbers differ, and the
  default is the deterministic text.

- Extraction uses Claude (`CLAUDE_MODEL`, forced `submit_extracted_bill` tool call) when
  `ANTHROPIC_API_KEY` is set, otherwise a deterministic row parser. Either way the LLM only
  structures text; prices, totals and verdicts come from `app/forensics/`. If the live Claude
  call fails (API error, 3 invalid replies) the worker falls back to the deterministic parser.
  Both paths run `llm_extractor.sanitize_bill_payload` (drops credit/coupon and zero-quantity
  rows, clamps strings, renumbers lines) before contract validation.

- GST slabs follow the 56th GST Council (from 22 Sept 2025): medicines and medical
  consumables are 5% in the catalogue. `rules.statutory_tax_rate` still allows 12% on those
  lines when the invoice date is before 2025-09-22; the engine takes `invoice_date=`.

- Failed jobs store a plain-English `error_message` (`worker.tasks.user_error_message`);
  tracebacks go to the worker log only. `POST /api/v1/jobs/{id}/retry` re-queues a FAILED job,
  or one stuck QUEUED/PROCESSING for over 5 minutes, under a fresh ARQ job id.

```bash
# Frontend (from frontend/; needs the API and worker running)
npm install
npm run dev                     # http://localhost:3000
npm run build && npm run start  # production
npm run typecheck
```

- The npm scripts call `node node_modules/...` directly: npm's Windows `.cmd` shims break on
  the `&` in this repo's folder name.
- The frontend never turns money into a JS `number`. API decimals stay strings and are
  formatted/compared with `BigInt` in `src/lib/format.ts` (ROUND_HALF_UP, ₹ lakh grouping).
- OCR uses `rapidocr` (the maintained successor of `rapidocr-onnxruntime`, which does not
  install on Python ≥ 3.13). Digital PDFs skip OCR and use the embedded text layer.

## Conventions
- The database schema changes **only** through Alembic revisions in `backend/alembic/versions/`.
  The ORM models and the migrations must stay identical.
- Constraint names follow the `NAMING_CONVENTION` in `app/models/forensics.py`.
- Enum-like columns (`status`, `severity`, `category`, …) are `String` columns protected by `CHECK`
  constraints. Their Python `StrEnum`s are in `app/models/forensics.py`.
- `settings` loads `.env` from either the repo root or `backend/`, so commands work from both places.
