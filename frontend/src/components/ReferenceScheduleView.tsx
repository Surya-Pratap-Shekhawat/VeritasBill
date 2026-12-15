"use client";

import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
  type SortingState,
} from "@tanstack/react-table";
import { ArrowDown, ArrowUp, Beaker, Database, LoaderCircle, Search, X } from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";

import { ConfidenceBadge } from "@/components/Badges";
import { ApiError, listReferenceItems, testReferenceMatch } from "@/lib/api";
import {
  compareDecimal,
  confidenceMeter,
  formatConfidence,
  formatMoney,
  formatPercent,
  humanizeCode,
} from "@/lib/format";
import { cn } from "@/lib/utils";
import {
  ITEM_CATEGORIES,
  type ItemCategory,
  type ReferenceItemOut,
  type ReferenceMatchResponse,
  type ResolverCandidateOut,
} from "@/types/forensics";

/** The reference catalogue is priced in rupees. */
const CATALOGUE_CURRENCY = "INR";
const MATCH_DEBOUNCE_MS = 320;
const SEARCH_DEBOUNCE_MS = 220;
const CATALOGUE_LIMIT = 500;

const QUICK_FILLS: readonly string[] = [
  "INJ PANTOP 40 IV",
  "AUGMENTIN 625 (1X10)",
  "CBC BLOOD TEST",
  "TAB PCM 650 (1x15)",
  "ICU ROOM CHARGES",
  "BRAKE PAD KIT FRONT OEM",
];

function useDebounced<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);
  return debounced;
}

function messageOf(error: unknown, fallback: string): string {
  return error instanceof ApiError ? error.message : fallback;
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

function PanelTitle({ icon, children, aside }: { icon: ReactNode; children: ReactNode; aside?: ReactNode }) {
  return (
    <div className="flex h-10 shrink-0 items-center gap-2 border-b border-line px-4">
      <span className="text-zinc-500">{icon}</span>
      <h2 className="text-[11px] font-medium tracking-[0.12em] text-zinc-400 uppercase">{children}</h2>
      <span className="flex-1" />
      {aside}
    </div>
  );
}

function Readout({ label, children, className }: { label: string; children: ReactNode; className?: string }) {
  return (
    <div className={cn("min-w-0 bg-surface px-3 py-2", className)}>
      <div className="text-[10.5px] tracking-[0.12em] text-zinc-500 uppercase">{label}</div>
      <div className="mt-0.5 min-w-0 text-[12px] text-zinc-200">{children}</div>
    </div>
  );
}

function Score({ value }: { value: string | null }) {
  return <span className={cn("num", value == null && "text-zinc-600")}>{value ?? "—"}</span>;
}

function CategorySelect({
  value,
  onChange,
  emptyLabel,
  id,
}: {
  value: ItemCategory | "";
  onChange: (value: ItemCategory | "") => void;
  emptyLabel: string;
  id?: string;
}) {
  return (
    <select
      id={id}
      value={value}
      onChange={(event) => onChange(event.target.value as ItemCategory | "")}
      className="h-8 rounded border border-line bg-well px-2 text-[12px] text-zinc-200 focus:border-zinc-500 focus:outline-none"
    >
      <option value="">{emptyLabel}</option>
      {ITEM_CATEGORIES.map((category) => (
        <option key={category} value={category}>
          {humanizeCode(category)}
        </option>
      ))}
    </select>
  );
}

// ---------------------------------------------------------------------------------------
// Live hybrid RRF tester
// ---------------------------------------------------------------------------------------

function ConfidenceBar({ value, threshold }: { value: string | null; threshold: string }) {
  const width = confidenceMeter(value);
  const mark = confidenceMeter(threshold);
  return (
    <div className="flex items-center gap-3">
      <div className="relative h-2 flex-1 overflow-visible rounded-sm border border-line bg-well">
        <div className="h-full rounded-sm bg-zinc-300 transition-[width] duration-300" style={{ width: `${width}%` }} />
        <span
          className="absolute -top-1 -bottom-1 w-px bg-zinc-500"
          style={{ left: `${mark}%` }}
          title={`Acceptance threshold ${formatConfidence(threshold)}`}
        />
      </div>
      <span className="num w-14 shrink-0 text-right text-[12px] text-zinc-100">{formatConfidence(value)}</span>
    </div>
  );
}

function CandidateTable({ candidates, matchedSku }: { candidates: ResolverCandidateOut[]; matchedSku: string | null }) {
  if (candidates.length === 0) {
    return (
      <p className="px-4 py-3 text-[12px] text-zinc-500">
        No Tier-2 candidates were retrieved: neither pg_trgm nor pgvector ranked any catalogue item.
      </p>
    );
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[720px] border-collapse text-[11.5px]">
        <thead>
          <tr className="border-b border-line text-[10.5px] tracking-wide text-zinc-500 uppercase">
            <th className="px-3 py-1.5 text-left font-medium">#</th>
            <th className="px-3 py-1.5 text-left font-medium">Candidate</th>
            <th className="px-3 py-1.5 text-right font-medium" title="pg_trgm rank · similarity">
              Lexical
            </th>
            <th className="px-3 py-1.5 text-right font-medium" title="pgvector rank · cosine similarity">
              Vector
            </th>
            <th className="px-3 py-1.5 text-right font-medium">RRF</th>
            <th className="px-3 py-1.5 text-right font-medium">Fused</th>
            <th className="px-3 py-1.5 text-right font-medium">Evidence</th>
          </tr>
        </thead>
        <tbody>
          {candidates.map((candidate) => {
            const chosen = candidate.sku_code === matchedSku;
            return (
              <tr
                key={candidate.sku_code}
                className={cn("border-b border-line/60 last:border-b-0", chosen ? "bg-active" : "hover:bg-hover")}
              >
                <td className="num px-3 py-1.5 text-zinc-500">{candidate.rank}</td>
                <td className="max-w-[260px] px-3 py-1.5">
                  <div className="flex items-center gap-1.5">
                    <span className={cn("num text-[11px]", chosen ? "text-zinc-100" : "text-zinc-400")}>
                      {candidate.sku_code}
                    </span>
                    {candidate.category_boosted && (
                      <span className="rounded-sm border border-line px-1 text-[9.5px] text-zinc-500" title="Category hint matched">
                        HINT
                      </span>
                    )}
                    {candidate.dosage_conflict && (
                      <span
                        className="rounded-sm border border-warning/40 bg-warning/10 px-1 text-[9.5px] text-warning"
                        title="Strength in the description contradicts this item; it is penalised"
                      >
                        DOSE ≠
                      </span>
                    )}
                  </div>
                  <div className="truncate text-zinc-500" title={candidate.canonical_name}>
                    {candidate.canonical_name}
                  </div>
                </td>
                <td className="px-3 py-1.5 text-right text-zinc-300">
                  <span className="num text-zinc-500">{candidate.lexical_rank ?? "—"}</span>
                  <span className="text-zinc-700"> · </span>
                  <Score value={candidate.lexical_similarity} />
                </td>
                <td className="px-3 py-1.5 text-right text-zinc-300">
                  <span className="num text-zinc-500">{candidate.vector_rank ?? "—"}</span>
                  <span className="text-zinc-700"> · </span>
                  <Score value={candidate.vector_similarity} />
                </td>
                <td className="px-3 py-1.5 text-right text-zinc-300">
                  <Score value={candidate.rrf_score} />
                </td>
                <td className="px-3 py-1.5 text-right text-zinc-300">
                  <Score value={candidate.fused_score} />
                </td>
                <td className={cn("px-3 py-1.5 text-right", chosen ? "text-zinc-100" : "text-zinc-300")}>
                  <Score value={candidate.evidence} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function MatchReadout({ result }: { result: ReferenceMatchResponse }) {
  const { match } = result;
  const reference = match.reference;
  const accepted = reference !== null;
  return (
    <div className="flex flex-col">
      <div className="grid grid-cols-2 gap-px border-b border-line bg-line md:grid-cols-4">
        <Readout label="Cleaned query" className="col-span-2">
          <span className="num block truncate" title={result.cleaned_query}>
            {result.cleaned_query || "—"}
          </span>
        </Readout>
        <Readout label="Expanded query" className="col-span-2">
          <span className="num block truncate" title={result.expanded_query}>
            {result.expanded_query || "—"}
          </span>
        </Readout>
        <Readout label="Dosage tokens" className="col-span-2">
          {result.dosage_tokens.length > 0 ? (
            <span className="flex flex-wrap gap-1">
              {result.dosage_tokens.map((token) => (
                <span key={token} className="num rounded-sm border border-line-strong bg-well px-1.5 text-[11px] text-zinc-200">
                  {token}
                </span>
              ))}
            </span>
          ) : (
            <span className="text-zinc-500">None detected</span>
          )}
        </Readout>
        <Readout label="Pack multiplier">
          <span className="num">×{result.pack_multiplier}</span>
        </Readout>
        <Readout label="Match tier">
          <span className="num">{match.match_method ?? "UNMATCHED"}</span>
        </Readout>
      </div>

      <div className="grid gap-px border-b border-line bg-line md:grid-cols-[1.4fr_1fr]">
        <div className="bg-surface px-4 py-3">
          <div className="mb-1.5 flex items-center justify-between gap-2">
            <span className="text-[10.5px] tracking-[0.12em] text-zinc-500 uppercase">Resolved reference</span>
            <ConfidenceBadge value={match.match_confidence} method={match.match_method} />
          </div>
          {accepted && reference ? (
            <>
              <div className="num text-[13px] text-zinc-50">{reference.sku_code}</div>
              <div className="truncate text-[12px] text-zinc-300" title={reference.canonical_name}>
                {reference.canonical_name}
              </div>
              <div className="mt-0.5 text-[11px] text-zinc-500">
                {humanizeCode(reference.category)} · per {reference.unit_of_measure} · {reference.regulatory_source}
              </div>
            </>
          ) : (
            <div className="text-[12px] text-zinc-400">
              No candidate cleared the threshold: the resolver abstains and the line stays unmatched.
            </div>
          )}
          <div className="mt-3">
            <ConfidenceBar value={match.match_confidence} threshold={result.confidence_threshold} />
            <div className="mt-1 flex justify-between text-[10.5px] text-zinc-600">
              <span>Confidence</span>
              <span>
                acceptance floor <span className="num">{formatConfidence(result.confidence_threshold)}</span>
              </span>
            </div>
          </div>
        </div>
        <div className="grid grid-cols-2 gap-px bg-line md:grid-cols-1">
          <Readout label="Effective ceiling (billed pack)">
            <span className="num text-[16px] text-zinc-50">
              {formatMoney(match.effective_ceiling_price, CATALOGUE_CURRENCY)}
            </span>
          </Readout>
          <Readout label="Catalogue ceiling · expected GST">
            <span className="num">
              {reference ? formatMoney(reference.ceiling_price, CATALOGUE_CURRENCY) : "—"}
              <span className="text-zinc-600"> / {reference?.unit_of_measure ?? "—"} · </span>
              {reference ? formatPercent(reference.expected_tax_rate) : "—"}
            </span>
          </Readout>
        </div>
      </div>

      <div className="flex items-center justify-between px-4 pt-3 pb-1.5">
        <span className="text-[10.5px] tracking-[0.12em] text-zinc-500 uppercase">
          Reciprocal-rank fusion · top {result.candidates.length}
        </span>
        <span className="text-[10.5px] text-zinc-600">
          RRF = Σ 1 / (60 + rank) over the pg_trgm and pgvector lists
        </span>
      </div>
      <CandidateTable candidates={result.candidates} matchedSku={reference?.sku_code ?? null} />
    </div>
  );
}

function HybridTester() {
  const [text, setText] = useState(QUICK_FILLS[0] ?? "");
  const [hint, setHint] = useState<ItemCategory | "">("");
  const [result, setResult] = useState<ReferenceMatchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const query = useDebounced(text.trim(), MATCH_DEBOUNCE_MS);

  useEffect(() => {
    if (!query) {
      setResult(null);
      setError(null);
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    testReferenceMatch({ raw_description: query, category_hint: hint || null }, controller.signal)
      .then((response) => {
        setResult(response);
        setError(null);
        setLoading(false);
      })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setError(messageOf(cause, "The resolver could not be reached."));
        setLoading(false);
      });
    return () => controller.abort();
  }, [query, hint]);

  return (
    <section className="inset-hairline flex min-w-0 flex-col rounded-md border border-line bg-surface">
      <PanelTitle
        icon={<Beaker size={13} />}
        aside={loading && <LoaderCircle size={13} className="animate-spin text-zinc-500" />}
      >
        Live Hybrid RRF Tester
      </PanelTitle>
      <div className="flex flex-col gap-2.5 border-b border-line px-4 py-3">
        <div className="flex gap-2">
          <label className="relative min-w-0 flex-1">
            <span className="sr-only">Raw receipt text</span>
            <input
              value={text}
              onChange={(event) => setText(event.target.value)}
              maxLength={500}
              spellCheck={false}
              placeholder="Type any messy receipt line, e.g. INJ PANTOP 40 IV"
              className="num h-9 w-full rounded border border-line-strong bg-well pr-8 pl-3 text-[13px] text-zinc-50 placeholder:text-zinc-600 focus:border-zinc-400 focus:outline-none"
            />
            {text && (
              <button
                type="button"
                onClick={() => setText("")}
                className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200"
                aria-label="Clear"
              >
                <X size={13} />
              </button>
            )}
          </label>
          <CategorySelect value={hint} onChange={setHint} emptyLabel="No category hint" />
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-zinc-600">Try</span>
          {QUICK_FILLS.map((sample) => (
            <button
              key={sample}
              type="button"
              onClick={() => setText(sample)}
              className={cn(
                "num h-6 rounded-sm border px-2 text-[11px] transition-colors",
                text === sample
                  ? "border-line-strong bg-active text-zinc-100"
                  : "border-line bg-well text-zinc-400 hover:bg-hover hover:text-zinc-200",
              )}
            >
              {sample}
            </button>
          ))}
        </div>
      </div>

      {error ? (
        <div role="alert" className="m-4 rounded border border-warning/40 bg-warning/10 px-2.5 py-2 text-[12px] text-warning">
          {error}
        </div>
      ) : result ? (
        <div className={cn("transition-opacity", loading && "opacity-60")}>
          <MatchReadout result={result} />
        </div>
      ) : (
        <p className="px-4 py-6 text-center text-[12px] text-zinc-500">
          {loading ? "Resolving…" : "Type a description to see how the resolver reads it."}
        </p>
      )}
    </section>
  );
}

// ---------------------------------------------------------------------------------------
// Catalogue
// ---------------------------------------------------------------------------------------

const CATALOGUE_COLUMNS: ColumnDef<ReferenceItemOut>[] = [
  {
    id: "sku",
    header: "SKU",
    accessorKey: "sku_code",
    cell: ({ row }) => <span className="num text-zinc-200">{row.original.sku_code}</span>,
  },
  {
    id: "name",
    header: "Canonical Name & Aliases",
    accessorKey: "canonical_name",
    cell: ({ row }) => (
      <div className="min-w-0">
        <div className="truncate text-zinc-100" title={row.original.canonical_name}>
          {row.original.canonical_name}
          {row.original.is_bundled_item && (
            <span
              className="ml-1.5 rounded-sm border border-line px-1 align-middle text-[9.5px] text-zinc-500"
              title="Routine consumable: included in room or procedure charges"
            >
              BUNDLED
            </span>
          )}
        </div>
        {row.original.aliases.length > 0 && (
          <div className="truncate text-[11px] text-zinc-500" title={row.original.aliases.join(" · ")}>
            {row.original.aliases.join(" · ")}
          </div>
        )}
      </div>
    ),
  },
  {
    id: "category",
    header: "Category",
    accessorKey: "category",
    cell: ({ row }) => <span className="text-zinc-400">{humanizeCode(row.original.category)}</span>,
  },
  {
    id: "unit",
    header: "Unit",
    accessorKey: "unit_of_measure",
    cell: ({ row }) => <span className="num text-zinc-400">{row.original.unit_of_measure}</span>,
  },
  {
    id: "ceiling",
    header: "Ceiling Price",
    accessorKey: "ceiling_price",
    sortingFn: (a, b) => compareDecimal(a.original.ceiling_price, b.original.ceiling_price),
    cell: ({ row }) => (
      <span className="num text-zinc-100">{formatMoney(row.original.ceiling_price, CATALOGUE_CURRENCY)}</span>
    ),
    meta: { align: "right" },
  },
  {
    id: "tax",
    header: "Expected Tax %",
    accessorKey: "expected_tax_rate",
    sortingFn: (a, b) => compareDecimal(a.original.expected_tax_rate, b.original.expected_tax_rate),
    cell: ({ row }) => <span className="num text-zinc-300">{formatPercent(row.original.expected_tax_rate)}</span>,
    meta: { align: "right" },
  },
  {
    id: "source",
    header: "Regulatory Source",
    accessorKey: "regulatory_source",
    cell: ({ row }) => <span className="num text-[11px] text-zinc-400">{row.original.regulatory_source}</span>,
  },
];

const COLUMN_WIDTHS: Record<string, string> = {
  sku: "w-[170px]",
  name: "",
  category: "w-[110px]",
  unit: "w-[64px]",
  ceiling: "w-[120px]",
  tax: "w-[110px]",
  source: "w-[200px]",
};

function isRightAligned(meta: unknown): boolean {
  return typeof meta === "object" && meta !== null && (meta as { align?: string }).align === "right";
}

function CatalogueTable() {
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState<ItemCategory | "">("");
  const [items, setItems] = useState<ReferenceItemOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sorting, setSorting] = useState<SortingState>([]);
  const q = useDebounced(search.trim(), SEARCH_DEBOUNCE_MS);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    listReferenceItems({ q, category: category || null, limit: CATALOGUE_LIMIT }, controller.signal)
      .then((rows) => {
        setItems(rows);
        setError(null);
        setLoading(false);
      })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setError(messageOf(cause, "Could not load the reference catalogue."));
        setLoading(false);
      });
    return () => controller.abort();
  }, [q, category]);

  const table = useReactTable({
    data: items,
    columns: CATALOGUE_COLUMNS,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  const counts = useMemo(() => {
    const byCategory = new Map<ItemCategory, number>();
    for (const item of items) byCategory.set(item.category, (byCategory.get(item.category) ?? 0) + 1);
    return byCategory;
  }, [items]);

  return (
    <section className="inset-hairline flex min-h-[420px] min-w-0 flex-col rounded-md border border-line bg-surface">
      <PanelTitle
        icon={<Database size={13} />}
        aside={
          <span className="num text-[11px] text-zinc-500">
            {loading ? "loading…" : `${items.length} item${items.length === 1 ? "" : "s"}`}
          </span>
        }
      >
        Regulated Price Schedule
      </PanelTitle>
      <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2.5">
        <label className="relative min-w-[220px] flex-1">
          <span className="sr-only">Search the catalogue</span>
          <Search size={13} className="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-zinc-500" />
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search SKU, name, alias or source"
            className="h-8 w-full rounded border border-line bg-well pr-2 pl-8 text-[12px] text-zinc-100 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none"
          />
        </label>
        <CategorySelect value={category} onChange={setCategory} emptyLabel="All categories" />
        <div className="flex flex-wrap gap-1">
          {ITEM_CATEGORIES.filter((key) => counts.has(key)).map((key) => (
            <span key={key} className="rounded-sm border border-line bg-well px-1.5 py-0.5 text-[10.5px] text-zinc-500">
              {humanizeCode(key)} <span className="num text-zinc-300">{counts.get(key)}</span>
            </span>
          ))}
        </div>
      </div>

      {error ? (
        <div role="alert" className="m-4 rounded border border-warning/40 bg-warning/10 px-2.5 py-2 text-[12px] text-warning">
          {error}
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-auto">
          <table className="w-full min-w-[960px] table-fixed border-collapse text-[12px]">
            <thead className="sticky top-0 z-10 bg-surface">
              {table.getHeaderGroups().map((group) => (
                <tr key={group.id} className="border-b border-line">
                  {group.headers.map((header) => {
                    const sorted = header.column.getIsSorted();
                    const right = isRightAligned(header.column.columnDef.meta);
                    return (
                      <th
                        key={header.id}
                        className={cn(
                          "px-3 py-2 text-[10.5px] font-medium tracking-wide text-zinc-500 uppercase",
                          COLUMN_WIDTHS[header.id],
                          right ? "text-right" : "text-left",
                        )}
                        aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : "none"}
                      >
                        <button
                          type="button"
                          onClick={header.column.getToggleSortingHandler()}
                          className={cn("inline-flex items-center gap-1 hover:text-zinc-200", right && "flex-row-reverse")}
                        >
                          {flexRender(header.column.columnDef.header, header.getContext())}
                          {sorted === "asc" && <ArrowUp size={11} />}
                          {sorted === "desc" && <ArrowDown size={11} />}
                        </button>
                      </th>
                    );
                  })}
                </tr>
              ))}
            </thead>
            <tbody>
              {table.getRowModel().rows.map((row) => (
                <tr key={row.id} className="border-b border-line/60 hover:bg-hover">
                  {row.getVisibleCells().map((cell) => (
                    <td
                      key={cell.id}
                      className={cn(
                        "truncate px-3 py-2 align-top",
                        isRightAligned(cell.column.columnDef.meta) && "text-right",
                      )}
                    >
                      {flexRender(cell.column.columnDef.cell, cell.getContext())}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          {!loading && items.length === 0 && (
            <p className="px-4 py-8 text-center text-[12px] text-zinc-500">
              {q || category ? "No reference items match this filter." : "The catalogue is empty. Run the seed script."}
            </p>
          )}
        </div>
      )}
    </section>
  );
}

/** Full-viewport "Price Schedule & RRF Lab" tab. */
export function ReferenceScheduleView() {
  return (
    <div className="dot-grid h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[1400px] flex-col gap-4 p-4 lg:p-6">
        <div className="flex flex-wrap items-end justify-between gap-2">
          <div>
            <h1 className="text-[15px] font-medium text-zinc-100">Price Schedule & RRF Lab</h1>
            <p className="text-[12px] text-zinc-500">
              Tier 1 resolves exact SKUs and aliases. Tier 2 fuses pg_trgm and pgvector rankings with reciprocal-rank
              fusion and abstains below the acceptance floor. Prices and verdicts never come from this step.
            </p>
          </div>
        </div>
        <HybridTester />
        <CatalogueTable />
      </div>
    </div>
  );
}
