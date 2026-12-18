"use client";

import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
  type SortingState,
} from "@tanstack/react-table";
import { ChevronDown, ChevronRight, ChevronUp, LoaderCircle, Search, X } from "lucide-react";
import { useEffect, useState, type FormEvent, type ReactNode } from "react";

import { ApiError, listReferenceItems, testReferenceMatch } from "@/lib/api";
import {
  compareDecimal,
  confidenceMeter,
  formatConfidence,
  formatMoney,
  formatPercent,
  matchMethodLabel,
  sourceLabel,
} from "@/lib/format";
import { cn } from "@/lib/utils";
import {
  ITEM_CATEGORIES,
  type ItemCategory,
  type ReferenceItemOut,
  type ReferenceMatchResponse,
  type ResolverCandidateOut,
} from "@/types/forensics";

/** The rate schedules are priced in rupees. */
const CATALOGUE_CURRENCY = "INR";
const SEARCH_DEBOUNCE_MS = 220;
const CATALOGUE_LIMIT = 500;

const EXAMPLES: readonly string[] = ["INJ PANTOP 40 IV", "AUGMENTIN 625 (1X10)", "CBC BLOOD TEST", "FRT BRK PAD R&R"];

const CATEGORY_LABELS: Record<ItemCategory, string> = {
  PHARMACY: "Pharmacy",
  DIAGNOSTIC: "Diagnostics",
  CONSUMABLE: "Consumables",
  PROCEDURE: "Procedures",
  AUTO_LABOR: "Auto Labor",
  AUTO_PART: "Auto Parts",
};

type Tab = "catalog" | "tester";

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

function ErrorNote({ children }: { children: ReactNode }) {
  return (
    <div role="alert" className="rounded-md border border-critical-line bg-critical-soft px-3 py-2 text-[12px] text-fg">
      {children}
    </div>
  );
}

// ---------------------------------------------------------------------------------------
// Catalog
// ---------------------------------------------------------------------------------------

const CATALOGUE_COLUMNS: ColumnDef<ReferenceItemOut>[] = [
  {
    id: "sku",
    header: "SKU",
    accessorKey: "sku_code",
    cell: ({ row }) => <span className="num text-[12px] text-fg-2">{row.original.sku_code}</span>,
  },
  {
    id: "name",
    header: "Item & Aliases",
    accessorKey: "canonical_name",
    cell: ({ row }) => (
      <div className="min-w-0">
        <div className="text-fg">
          {row.original.canonical_name}
          {row.original.is_bundled_item && (
            <span className="text-[11px] text-fg-3" title="Routine consumable: included in room or procedure charges">
              {" "}
              · bundled
            </span>
          )}
        </div>
        {row.original.aliases.length > 0 && (
          <div className="mt-0.5 text-[11px] leading-snug text-fg-3">{row.original.aliases.join(" · ")}</div>
        )}
      </div>
    ),
  },
  {
    id: "category",
    header: "Category",
    accessorKey: "category",
    cell: ({ row }) => <span className="text-fg-2">{CATEGORY_LABELS[row.original.category]}</span>,
  },
  {
    id: "unit",
    header: "Unit",
    accessorKey: "unit_of_measure",
    cell: ({ row }) => <span className="num text-[12px] text-fg-2">{row.original.unit_of_measure}</span>,
  },
  {
    id: "ceiling",
    header: "Ceiling Price",
    accessorKey: "ceiling_price",
    sortingFn: (a, b) => compareDecimal(a.original.ceiling_price, b.original.ceiling_price),
    cell: ({ row }) => <span className="num text-fg">{formatMoney(row.original.ceiling_price, CATALOGUE_CURRENCY)}</span>,
    meta: { align: "right" },
  },
  {
    id: "tax",
    header: "Tax %",
    accessorKey: "expected_tax_rate",
    sortingFn: (a, b) => compareDecimal(a.original.expected_tax_rate, b.original.expected_tax_rate),
    cell: ({ row }) => <span className="num text-fg-2">{formatPercent(row.original.expected_tax_rate)}</span>,
    meta: { align: "right" },
  },
  {
    id: "source",
    header: "Source",
    accessorKey: "regulatory_source",
    cell: ({ row }) => <span className="text-[12px] text-fg-3">{sourceLabel(row.original.regulatory_source)}</span>,
  },
];

const COLUMN_WIDTHS: Record<string, string> = {
  sku: "w-[180px]",
  name: "",
  category: "w-[120px]",
  unit: "w-[72px]",
  ceiling: "w-[120px]",
  tax: "w-[80px]",
  source: "w-[200px]",
};

function isRightAligned(meta: unknown): boolean {
  return typeof meta === "object" && meta !== null && (meta as { align?: string }).align === "right";
}

function Catalog({ onTotal }: { onTotal: (total: number) => void }) {
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState<ItemCategory | null>(null);
  const [items, setItems] = useState<ReferenceItemOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sorting, setSorting] = useState<SortingState>([]);
  const q = useDebounced(search.trim(), SEARCH_DEBOUNCE_MS);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    listReferenceItems({ q, category, limit: CATALOGUE_LIMIT }, controller.signal)
      .then((rows) => {
        setItems(rows);
        setError(null);
        setLoading(false);
        if (!q && !category) onTotal(rows.length);
      })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setError(messageOf(cause, "Could not load the rate schedules."));
        setLoading(false);
      });
    return () => controller.abort();
  }, [q, category, onTotal]);

  const table = useReactTable({
    data: items,
    columns: CATALOGUE_COLUMNS,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex shrink-0 flex-wrap items-center gap-x-5 gap-y-2 border-b border-line-subtle px-6 py-2.5">
        <label className="relative w-full max-w-[280px]">
          <span className="sr-only">Search rate schedules</span>
          <Search size={12} className="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-fg-3" />
          <input
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search SKU, name, alias or source"
            className="h-7 w-full rounded border border-white/[0.08] bg-recessed pr-2 pl-7 text-[12px] text-fg transition-colors placeholder:text-fg-3 focus:border-line-strong focus:outline-none"
          />
        </label>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1" role="tablist" aria-label="Category">
          {([null, ...ITEM_CATEGORIES] as const).map((key) => {
            const active = category === key;
            return (
              <button
                key={key ?? "all"}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setCategory(key)}
                className={cn(
                  "relative h-7 text-[12px] whitespace-nowrap transition-colors",
                  active ? "text-fg" : "text-fg-2 hover:text-fg",
                )}
              >
                {key ? CATEGORY_LABELS[key] : "All"}
                {active && <span className="absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-fg" />}
              </button>
            );
          })}
        </div>
        {loading && <LoaderCircle size={13} className="ml-auto animate-spin text-fg-3" aria-label="Loading" />}
      </div>

      {error ? (
        <div className="p-6">
          <ErrorNote>{error}</ErrorNote>
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-auto">
          <table className="w-full min-w-[920px] table-fixed border-separate border-spacing-0 text-[13px]">
            <thead className="sticky top-0 z-10">
              {table.getHeaderGroups().map((group) => (
                <tr key={group.id}>
                  {group.headers.map((header, index) => {
                    const sorted = header.column.getIsSorted();
                    const right = isRightAligned(header.column.columnDef.meta);
                    return (
                      <th
                        key={header.id}
                        className={cn(
                          "h-8 border-b border-white/[0.08] bg-raised px-3 align-middle text-[11px] font-medium text-fg-2",
                          index === 0 && "pl-6",
                          COLUMN_WIDTHS[header.id],
                          right ? "text-right" : "text-left",
                        )}
                        aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : "none"}
                      >
                        <button
                          type="button"
                          onClick={header.column.getToggleSortingHandler()}
                          className={cn(
                            "group/sort inline-flex items-center gap-0.5 align-middle transition-colors hover:text-fg",
                            right && "flex-row-reverse",
                            sorted && "text-fg",
                          )}
                        >
                          {flexRender(header.column.columnDef.header, header.getContext())}
                          {sorted === "desc" ? (
                            <ChevronDown size={12} />
                          ) : (
                            <ChevronUp size={12} className={cn(!sorted && "opacity-0 group-hover/sort:opacity-60")} />
                          )}
                        </button>
                      </th>
                    );
                  })}
                </tr>
              ))}
            </thead>
            <tbody>
              {table.getRowModel().rows.map((row) => (
                <tr key={row.id} className="transition-colors hover:bg-hover">
                  {row.getVisibleCells().map((cell, index) => (
                    <td
                      key={cell.id}
                      className={cn(
                        "border-b border-white/[0.05] px-3 py-2 align-top break-words",
                        index === 0 && "pl-6",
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
            <p className="px-6 py-12 text-center text-[12px] text-fg-2">
              {q || category ? "No items match this filter." : "No rate schedules are loaded yet. Run the seed script."}
            </p>
          )}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------------------
// Match Tester
// ---------------------------------------------------------------------------------------

function Field({ label, children, title }: { label: string; children: ReactNode; title?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-4 py-1.5 text-[12px]" title={title}>
      <span className="shrink-0 text-fg-3">{label}</span>
      <span className="min-w-0 text-right break-words text-fg">{children}</span>
    </div>
  );
}

function Candidates({ candidates, matchedSku }: { candidates: ResolverCandidateOut[]; matchedSku: string | null }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="mt-4 overflow-hidden rounded-lg border border-white/[0.09] bg-surface">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        className="flex w-full items-center gap-2 px-4 py-2.5 text-left text-[12px] text-fg-2 transition-colors hover:bg-hover hover:text-fg"
        title="Fuzzy (pg_trgm trigram) and semantic (pgvector) rankings, combined with reciprocal-rank fusion"
      >
        <ChevronRight size={13} className={cn("transition-transform", open && "rotate-90")} />
        Ranked candidates
        <span className="num text-fg-3">{candidates.length}</span>
      </button>
      {open &&
        (candidates.length === 0 ? (
          <p className="border-t border-line-subtle px-4 py-3 text-[12px] text-fg-3">
            No fuzzy or semantic candidates were found.
          </p>
        ) : (
          <div className="overflow-x-auto border-t border-line-subtle">
            <table className="w-full min-w-[640px] border-collapse text-[12px]">
              <thead>
                <tr className="text-[11px] text-fg-2">
                  <th className="px-4 py-2 text-left font-medium">Candidate</th>
                  <th className="px-3 py-2 text-right font-medium" title="pg_trgm rank · trigram similarity">
                    Text rank · score
                  </th>
                  <th className="px-3 py-2 text-right font-medium" title="pgvector rank · cosine similarity">
                    Meaning rank · score
                  </th>
                  <th className="px-4 py-2 text-right font-medium" title="Fused evidence after dosage and category adjustments">
                    Evidence
                  </th>
                </tr>
              </thead>
              <tbody>
                {candidates.map((candidate) => {
                  const chosen = candidate.sku_code === matchedSku;
                  return (
                    <tr key={candidate.sku_code} className={cn("border-t border-white/[0.05]", chosen && "bg-selected")}>
                      <td className="px-4 py-2">
                        <div className="text-fg">{candidate.canonical_name}</div>
                        <div className="mt-0.5 text-[11px] text-fg-3">
                          <span className="num">{candidate.sku_code}</span>
                          {candidate.category_boosted && " · category hint"}
                          {candidate.dosage_conflict && <span className="text-warning"> · strength differs</span>}
                        </div>
                      </td>
                      <td className="num px-3 py-2 text-right text-fg-2">
                        {candidate.lexical_rank ?? "—"} · {candidate.lexical_similarity ?? "—"}
                      </td>
                      <td className="num px-3 py-2 text-right text-fg-2">
                        {candidate.vector_rank ?? "—"} · {candidate.vector_similarity ?? "—"}
                      </td>
                      <td className={cn("num px-4 py-2 text-right", chosen ? "text-fg" : "text-fg-2")}>
                        {candidate.evidence}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ))}
    </div>
  );
}

function MatchResult({ result }: { result: ReferenceMatchResponse }) {
  const { match } = result;
  const reference = match.reference;
  const width = confidenceMeter(match.match_confidence);
  const floor = confidenceMeter(result.confidence_threshold);
  return (
    <>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <section className="rounded-lg border border-white/[0.09] bg-surface p-4">
          <h3 className="mb-2 text-[13px] font-medium text-fg">Normalization</h3>
          <div className="divide-y divide-white/[0.05]">
            <Field label="Expanded text">
              <span className="num">{result.expanded_query || "—"}</span>
            </Field>
            <Field label="Dosage tokens">
              <span className="num">{result.dosage_tokens.length > 0 ? result.dosage_tokens.join(", ") : "None"}</span>
            </Field>
            <Field label="Pack multiplier">
              <span className="num">×{result.pack_multiplier}</span>
            </Field>
          </div>
        </section>

        <section className="rounded-lg border border-white/[0.09] bg-surface p-4">
          <h3 className="mb-2 text-[13px] font-medium text-fg">Resolved Match</h3>
          {reference ? (
            <div className="divide-y divide-white/[0.05]">
              <Field label="Canonical item">{reference.canonical_name}</Field>
              <Field label="SKU">
                <span className="num">{reference.sku_code}</span>
              </Field>
              <Field label="Method" title={match.match_method ?? undefined}>
                {matchMethodLabel(match.match_method)}
              </Field>
              <div className="py-2">
                <div className="mb-1.5 flex items-baseline justify-between text-[12px]">
                  <span className="text-fg-3">Confidence</span>
                  <span className="num text-fg">{formatConfidence(match.match_confidence)}</span>
                </div>
                <div className="relative h-1 rounded-full bg-white/[0.08]">
                  <div className="h-full rounded-full bg-verified" style={{ width: `${width}%` }} />
                  <span
                    className="absolute -top-1 -bottom-1 w-px bg-fg-3"
                    style={{ left: `${floor}%` }}
                    title={`Minimum confidence ${formatConfidence(result.confidence_threshold)}`}
                  />
                </div>
              </div>
              <Field label="Unit · effective ceiling">
                <span className="num">
                  {match.unit_of_measure ?? reference.unit_of_measure} ·{" "}
                  {formatMoney(match.effective_ceiling_price ?? reference.ceiling_price, CATALOGUE_CURRENCY)}
                </span>
              </Field>
            </div>
          ) : (
            <p className="text-[12px] leading-relaxed text-fg-2">
              No item reached the minimum confidence of{" "}
              <span className="num">{formatConfidence(result.confidence_threshold)}</span>, so this text would be marked
              “Not in schedule”.
            </p>
          )}
        </section>
      </div>
      <Candidates candidates={result.candidates} matchedSku={reference?.sku_code ?? null} />
    </>
  );
}

function MatchTester() {
  const [text, setText] = useState(EXAMPLES[0] ?? "");
  const [hint, setHint] = useState<ItemCategory | "">("");
  const [request, setRequest] = useState<{ text: string; hint: ItemCategory | ""; nonce: number } | null>(null);
  const [result, setResult] = useState<ReferenceMatchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!request) return;
    const controller = new AbortController();
    setLoading(true);
    testReferenceMatch({ raw_description: request.text, category_hint: request.hint || null }, controller.signal)
      .then((response) => {
        setResult(response);
        setError(null);
        setLoading(false);
      })
      .catch((cause: unknown) => {
        if (isAbort(cause)) return;
        setError(messageOf(cause, "The matcher could not be reached."));
        setLoading(false);
      });
    return () => controller.abort();
  }, [request]);

  const run = (value: string) => {
    const trimmed = value.trim();
    if (!trimmed) return;
    setRequest({ text: trimmed, hint, nonce: Date.now() });
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    run(text);
  };

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="w-full max-w-[828px] px-6 py-6">
        <p className="mb-4 text-[13px] text-fg-2">
          Type a line as it appears on a bill to see which rate-schedule item it matches and the ceiling that applies.
        </p>
        <form onSubmit={submit} className="flex flex-wrap gap-2">
          <label className="relative min-w-[240px] flex-1">
            <span className="sr-only">Bill line text</span>
            <input
              value={text}
              onChange={(event) => setText(event.target.value)}
              maxLength={500}
              spellCheck={false}
              placeholder="e.g. INJ PANTOP 40 IV"
              className="num h-8 w-full rounded border border-line bg-recessed pr-8 pl-3 text-[13px] text-fg transition-colors placeholder:font-sans placeholder:text-fg-3 focus:border-line-strong focus:outline-none"
            />
            {text && (
              <button
                type="button"
                onClick={() => setText("")}
                className="absolute top-1/2 right-1.5 flex size-5 -translate-y-1/2 items-center justify-center rounded text-fg-3 hover:bg-hover hover:text-fg"
                aria-label="Clear"
              >
                <X size={12} />
              </button>
            )}
          </label>
          <select
            value={hint}
            onChange={(event) => setHint(event.target.value as ItemCategory | "")}
            aria-label="Category hint"
            className="h-8 rounded border border-line bg-recessed pl-2.5 text-[12.5px] text-fg transition-colors focus:border-line-strong focus:outline-none"
          >
            <option value="">Any category</option>
            {ITEM_CATEGORIES.map((category) => (
              <option key={category} value={category}>
                {CATEGORY_LABELS[category]}
              </option>
            ))}
          </select>
          <button
            type="submit"
            disabled={!text.trim() || loading}
            className="flex h-8 items-center gap-1.5 rounded bg-cta px-3.5 text-[12.5px] font-medium text-cta-fg transition-colors hover:bg-cta-hover disabled:cursor-not-allowed disabled:bg-white/[0.07] disabled:text-fg-3"
          >
            {loading && <LoaderCircle size={13} className="animate-spin" />}
            Test Match
          </button>
        </form>
        <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px]">
          <span className="text-fg-3">Examples:</span>
          {EXAMPLES.map((example) => (
            <button
              key={example}
              type="button"
              onClick={() => {
                setText(example);
                run(example);
              }}
              className="num text-fg-2 underline-offset-2 transition-colors hover:text-fg hover:underline"
            >
              {example}
            </button>
          ))}
        </div>

        <div className={cn("mt-6 transition-opacity", loading && result && "opacity-60")}>
          {error ? (
            <ErrorNote>{error}</ErrorNote>
          ) : result ? (
            <MatchResult result={result} />
          ) : (
            <p className="rounded-lg border border-dashed border-white/[0.1] px-4 py-10 text-center text-[12px] text-fg-3">
              {loading ? "Matching…" : "Results appear here."}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------------------
// View
// ---------------------------------------------------------------------------------------

export function ReferenceScheduleView() {
  const [tab, setTab] = useState<Tab>("catalog");
  const [total, setTotal] = useState<number | null>(null);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 px-6 pt-6">
        <div className="flex items-baseline gap-3">
          <h1 className="text-[18px] font-medium tracking-[-0.02em] text-fg">Rate Schedules</h1>
          {total !== null && (
            <span className="text-[12px] text-fg-3">
              <span className="num">{total}</span> items
            </span>
          )}
        </div>
        <div className="mt-3 flex gap-5 border-b border-line-subtle" role="tablist" aria-label="Rate schedule views">
          {(
            [
              ["catalog", "Catalog"],
              ["tester", "Match Tester"],
            ] as const
          ).map(([key, label]) => {
            const active = tab === key;
            return (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setTab(key)}
                className={cn(
                  "relative h-9 text-[13px] transition-colors",
                  active ? "text-fg" : "text-fg-2 hover:text-fg",
                )}
              >
                {label}
                {active && <span className="absolute inset-x-0 -bottom-px h-0.5 rounded-full bg-fg" />}
              </button>
            );
          })}
        </div>
      </div>
      {/* Both stay mounted so switching tabs keeps filters and results. */}
      <div className={cn("min-h-0 flex-1 flex-col", tab === "catalog" ? "flex" : "hidden")}>
        <Catalog onTotal={setTotal} />
      </div>
      <div className={cn("min-h-0 flex-1 flex-col", tab === "tester" ? "flex" : "hidden")}>
        <MatchTester />
      </div>
    </div>
  );
}
