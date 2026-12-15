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
- Look: an industrial dark-mode financial workstation.
  - Canvas `#09090B`, panels `#111114`, hover rows `#18181B`, borders `1px solid #27272A`, radius `4px–6px`.
  - Surface tiers (tokens in `globals.css`): well `#0E0E12` (inputs, document sheets), surface
    `#141419` (cards, drawers, dialogs), active/selected row `#1C1C22`. Utilities: `inset-hairline`
    (1px top highlight) and `dot-grid` (20px `#27272A` dots, empty canvases only).
- **Forbidden:** purple/indigo/cyan gradients, glassmorphism, marketing hero sections, decorative bloat.
- Type: Geist Sans for UI text. Geist Mono / JetBrains Mono with `tabular-nums` for **every** number.
- Color is reserved for audit status only:
  - Crimson `#EF4444`: overcharge
  - Amber `#F59E0B`: warning / tax anomaly
  - Emerald `#10B981`: verified fair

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
    │   │                       #   dispute_generator (deterministic dispute notice)
    │   ├── data/               # curated reference price catalogue (Decimal ceilings)
    │   ├── scripts/            # CLI entry points (seed_reference_data)
    │   ├── forensics/          # deterministic rule engine: rules.py (7 rules) + engine.py (rollup)
    │   ├── api/                # FastAPI routes: /api/v1/jobs (upload, samples, report, SSE, pages,
    │   │                       #   file, dispute-letter) and /api/v1/reference (items, test-match)
    │   ├── worker/             # ARQ task (process_audit_job) + Redis progress publisher
    │   └── main.py             # FastAPI app (lifespan opens the ARQ pool)
    ├── eval/                   # run_benchmark.py: 30-bill synthetic benchmark -> benchmark_report.json
    └── tests/
└── frontend/                   # Next.js 15 forensic workstation (App Router, Tailwind v4)
    ├── next.config.ts          # rewrites /api/* -> BACKEND_URL (default http://127.0.0.1:8000)
    └── src/
        ├── app/                # layout (Geist fonts), globals.css (tokens), page.tsx (shell)
        ├── components/         # TopCommandBar, CaseSidebar, UploadDropzone, PipelineTelemetry,
        │                       #   DocumentInspector, AuditKpiStrip, AuditLedgerTable, LineForensicDrawer,
        │                       #   DisputeDossierDrawer, ReferenceScheduleView (RRF Lab), CommandPalette,
        │                       #   QuickGuideModal ("?": pipeline, 7 rules, shortcuts)
        ├── lib/                # api.ts (typed client + SSE/poll), format.ts (BigInt decimals), ledger.ts,
        │                       #   samples.ts (live sample case cards)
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

# Benchmark (from backend/; needs the seeded database). Writes eval/benchmark_report.json
python -m eval.run_benchmark                    # --extractor deterministic|claude|auto, --seed N
```

- The dispute letter's optional `?polish=true` lets Claude reword the summary paragraph only;
  `dispute_generator.numbers_preserved` rejects any rewrite whose numbers differ, and the
  default is the deterministic text.

- Extraction uses Claude (`CLAUDE_MODEL`, forced `submit_extracted_bill` tool call) when
  `ANTHROPIC_API_KEY` is set, otherwise a deterministic row parser. Either way the LLM only
  structures text; prices, totals and verdicts come from `app/forensics/`.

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
