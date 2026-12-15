"use client";

import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type Row,
  type SortingState,
} from "@tanstack/react-table";
import { ArrowDown, ArrowUp, ArrowUpDown, MousePointerClick, Search, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type RefObject } from "react";

import { ConfidenceBadge, SeverityPill, VerdictPill } from "@/components/Badges";
import {
  compareNullableDecimal,
  formatMoney,
  formatPercent,
  formatQuantity,
  humanizeCode,
  isPositive,
  padLine,
  VERDICT_RANK,
  verdictTone,
} from "@/lib/format";
import type { LedgerRow } from "@/lib/ledger";
import { cn } from "@/lib/utils";
import type { RuleFindingOut, VerdictStatus } from "@/types/forensics";

type FilterKey = "ALL" | VerdictStatus;

const FILTERS: ReadonlyArray<{ key: FilterKey; label: string }> = [
  { key: "ALL", label: "All" },
  { key: "CRITICAL", label: "Critical" },
  { key: "WARNING", label: "Warnings" },
  { key: "VERIFIED", label: "Verified" },
  { key: "UNMATCHED", label: "Unmatched" },
];

interface AuditLedgerTableProps {
  rows: LedgerRow[];
  documentFindings: RuleFindingOut[];
  currency: string;
  multiPage: boolean;
  selectedRowId: string | null;
  selectedFindingIndex: number | null;
  onSelectRow: (rowId: string) => void;
  onSelectDocumentFinding: (index: number) => void;
  /** Receives the visible (filtered + sorted) row order, for keyboard stepping. */
  visibleRowsRef: RefObject<string[]>;
  searchInputRef: RefObject<HTMLInputElement | null>;
}

const column = createColumnHelper<LedgerRow>();

/** Header tooltips. The money columns carry a dotted underline so the hint is discoverable. */
const HEADER_HINTS: Readonly<Record<string, string>> = {
  line: "Line number as printed on the bill (sort by bill order)",
  description: "Text as printed on the bill, with the reference catalogue item it resolved to and match confidence",
  qty: "Billed quantity",
  rate: "Per-unit price the vendor charged",
  ceiling: "Official NPPA / CGHS / OEM maximum allowed rate",
  tax: "GST rate applied on the bill, and the tax amount",
  total: "Line total as stated on the bill",
  overcharge: "Exact recoverable difference",
  verdict: "Worst finding on this line: Overcharge, Warning, Verified or Unmatched",
};
const EMPHASISED_HINTS = new Set(["ceiling", "overcharge"]);

function decimalSort(columnId: string) {
  return (a: Row<LedgerRow>, b: Row<LedgerRow>) =>
    compareNullableDecimal(a.getValue<string | null>(columnId), b.getValue<string | null>(columnId));
}

function matchesSearch(row: LedgerRow, query: string): boolean {
  if (!query) return true;
  const reference = row.item.reference;
  const haystack = [
    row.item.raw_description,
    reference?.canonical_name,
    reference?.sku_code,
    reference?.regulatory_source,
    ...(reference?.aliases ?? []),
    ...row.findings.map((finding) => finding.rule_code),
    `l${row.lineNumber}`,
    padLine(row.lineNumber),
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((term) => haystack.includes(term));
}

export function AuditLedgerTable({
  rows,
  documentFindings,
  currency,
  multiPage,
  selectedRowId,
  selectedFindingIndex,
  onSelectRow,
  onSelectDocumentFinding,
  visibleRowsRef,
  searchInputRef,
}: AuditLedgerTableProps) {
  const [filter, setFilter] = useState<FilterKey>("ALL");
  const [query, setQuery] = useState("");
  const [sorting, setSorting] = useState<SortingState>([{ id: "line", desc: false }]);
  const scrollRef = useRef<HTMLDivElement>(null);

  const counts = useMemo(() => {
    const result: Record<FilterKey, number> = { ALL: rows.length, CRITICAL: 0, WARNING: 0, VERIFIED: 0, UNMATCHED: 0 };
    for (const row of rows) result[row.status] += 1;
    return result;
  }, [rows]);

  const data = useMemo(
    () => rows.filter((row) => (filter === "ALL" || row.status === filter) && matchesSearch(row, query.trim())),
    [rows, filter, query],
  );

  const columns = useMemo(
    () => [
      column.accessor((row) => row.pageNumber * 100_000 + row.lineNumber, {
        id: "line",
        header: "#",
        sortingFn: "basic",
        cell: ({ row }) => (
          <span className="num text-zinc-500">
            {padLine(row.original.lineNumber)}
            {multiPage && <span className="ml-1 text-[10px] text-zinc-600">p{row.original.pageNumber}</span>}
          </span>
        ),
      }),
      column.accessor((row) => row.item.raw_description.toLowerCase(), {
        id: "description",
        header: "Line Description & Canonical Match",
        sortingFn: "alphanumeric",
        cell: ({ row }) => {
          const { item } = row.original;
          const reference = item.reference;
          return (
            <div className="min-w-0 py-1">
              <div className="truncate text-[12.5px] text-zinc-100" title={item.raw_description}>
                {item.raw_description}
              </div>
              {reference ? (
                <div className="mt-0.5 flex min-w-0 items-center gap-1.5 overflow-hidden text-[11px]">
                  <ConfidenceBadge value={item.match_confidence} />
                  <span className="num shrink-0 text-zinc-500">{reference.sku_code}</span>
                  <span className="truncate text-zinc-600" title={reference.canonical_name}>
                    {reference.canonical_name}
                  </span>
                </div>
              ) : (
                <div className="mt-0.5 text-[11px] text-zinc-600 italic">No catalogue match</div>
              )}
            </div>
          );
        },
      }),
      column.accessor((row) => row.item.quantity, {
        id: "qty",
        header: "Qty",
        sortingFn: decimalSort("qty"),
        cell: ({ getValue }) => <span className="num">{formatQuantity(getValue())}</span>,
      }),
      column.accessor((row) => row.item.unit_price, {
        id: "rate",
        header: "Billed Rate",
        sortingFn: decimalSort("rate"),
        cell: ({ row, getValue }) => (
          <span className={cn("num", row.original.rateAboveCeiling ? "text-critical" : "text-zinc-200")}>
            {formatMoney(getValue(), currency)}
          </span>
        ),
      }),
      column.accessor((row) => row.ceiling, {
        id: "ceiling",
        header: "Ceiling Rate",
        sortingFn: decimalSort("ceiling"),
        cell: ({ getValue }) => <span className="num text-zinc-400">{formatMoney(getValue(), currency)}</span>,
      }),
      column.accessor((row) => row.item.tax_amount, {
        id: "tax",
        header: "Tax",
        sortingFn: decimalSort("tax"),
        cell: ({ row }) => {
          const { item } = row.original;
          const flagged = row.original.findings.some((finding) => finding.rule_code === "TAX_SLAB_VIOLATION");
          return (
            <span className={cn("num flex flex-col items-end leading-tight", flagged ? "text-warning" : "text-zinc-400")}>
              <span>{item.tax_rate_applied != null ? formatPercent(item.tax_rate_applied) : "—"}</span>
              {isPositive(item.tax_amount) && (
                <span className="text-[10.5px] text-zinc-500">{formatMoney(item.tax_amount, currency)}</span>
              )}
            </span>
          );
        },
      }),
      column.accessor((row) => row.item.line_total, {
        id: "total",
        header: "Billed Total",
        sortingFn: decimalSort("total"),
        cell: ({ getValue }) => <span className="num text-zinc-100">{formatMoney(getValue(), currency)}</span>,
      }),
      column.accessor((row) => row.overcharge, {
        id: "overcharge",
        header: "Overcharge",
        sortingFn: decimalSort("overcharge"),
        cell: ({ getValue }) => {
          const value = getValue();
          return isPositive(value) ? (
            <span className="num font-medium text-critical">+{formatMoney(value, currency)}</span>
          ) : (
            <span className="num text-zinc-600">—</span>
          );
        },
      }),
      column.accessor((row) => VERDICT_RANK[row.status], {
        id: "verdict",
        header: "Verdict",
        sortingFn: "basic",
        cell: ({ row }) => <VerdictPill status={row.original.status} />,
      }),
    ],
    [currency, multiPage],
  );

  const table = useReactTable({
    data,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getRowId: (row) => row.id,
  });

  const visibleRows = table.getRowModel().rows;

  // Publish the on-screen order for ↑ / ↓ navigation.
  useEffect(() => {
    visibleRowsRef.current = visibleRows.map((row) => row.original.id);
  }, [visibleRows, visibleRowsRef]);

  // Keep the selected row in view (scrolls only this table's own viewport).
  useEffect(() => {
    const container = scrollRef.current;
    if (!container || !selectedRowId) return;
    const element = container.querySelector<HTMLElement>(`[data-row-id="${selectedRowId}"]`);
    if (!element) return;
    const header = container.querySelector("thead")?.getBoundingClientRect().height ?? 0;
    const containerRect = container.getBoundingClientRect();
    const rowRect = element.getBoundingClientRect();
    const top = rowRect.top - containerRect.top + container.scrollTop;
    const bottom = top + rowRect.height;
    if (top - header < container.scrollTop) {
      container.scrollTo({ top: top - header - 4, behavior: "smooth" });
    } else if (bottom > container.scrollTop + container.clientHeight) {
      container.scrollTo({ top: bottom - container.clientHeight + 4, behavior: "smooth" });
    }
  }, [selectedRowId, visibleRows]);

  const align: Record<string, string> = {
    line: "w-[44px] text-left",
    description: "text-left",
    qty: "w-[52px] text-right",
    rate: "w-[88px] text-right",
    ceiling: "w-[88px] text-right",
    tax: "w-[60px] text-right",
    total: "w-[100px] text-right",
    overcharge: "w-[96px] text-right",
    verdict: "w-[104px] text-left",
  };

  return (
    <div className="flex h-full min-h-0 flex-col bg-panel">
      {/* Filter tabs + search */}
      <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-line px-2 py-1.5">
        <div className="flex items-center gap-0.5" role="tablist" aria-label="Verdict filter">
          {FILTERS.map(({ key, label }) => {
            const active = filter === key;
            const tone = key === "ALL" ? null : verdictTone(key);
            return (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setFilter(key)}
                className={cn(
                  "flex h-6 items-center gap-1.5 rounded px-2 text-[11.5px]",
                  active ? "bg-elevated text-zinc-100 shadow-[inset_0_0_0_1px_#3f3f46]" : "text-zinc-500 hover:bg-hover hover:text-zinc-300",
                )}
              >
                {tone && <span className={cn("size-1.5 rounded-full", tone.dot)} />}
                {label}
                <span className="num text-[10.5px] text-zinc-500">{counts[key]}</span>
              </button>
            );
          })}
        </div>
        <div className="relative ml-auto w-full max-w-60 min-w-40 flex-1 sm:w-auto">
          <Search size={12} className="pointer-events-none absolute top-1/2 left-2 -translate-y-1/2 text-zinc-500" />
          <input
            ref={searchInputRef}
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                setQuery("");
                event.currentTarget.blur();
              }
            }}
            placeholder="Search lines, SKUs, rules"
            className="h-6 w-full rounded border border-line bg-canvas pr-12 pl-6 text-[11.5px] text-zinc-100 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none [&::-webkit-search-cancel-button]:hidden"
            aria-label="Search ledger"
          />
          {query ? (
            <button
              type="button"
              onClick={() => setQuery("")}
              className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded p-0.5 text-zinc-500 hover:text-zinc-200"
              aria-label="Clear search"
            >
              <X size={11} />
            </button>
          ) : (
            <kbd className="num pointer-events-none absolute top-1/2 right-1.5 -translate-y-1/2 rounded-sm border border-line px-1 text-[10px] text-zinc-600">
              /
            </kbd>
          )}
        </div>
      </div>

      {/* Document-level findings */}
      {documentFindings.length > 0 && (
        <div className="flex shrink-0 items-center gap-2 overflow-x-auto border-b border-line px-2 py-1.5">
          <span className="shrink-0 text-[10.5px] font-medium tracking-[0.12em] text-zinc-500">DOCUMENT</span>
          {documentFindings.map((finding, index) => (
            <button
              key={finding.id ?? `${finding.rule_code}-${index}`}
              type="button"
              onClick={() => onSelectDocumentFinding(index)}
              className={cn(
                "flex h-6 shrink-0 items-center gap-2 rounded border px-2 text-[11.5px] text-zinc-300 hover:bg-hover",
                selectedFindingIndex === index ? "border-zinc-400 bg-elevated" : "border-line",
              )}
            >
              <SeverityPill severity={finding.severity} />
              {humanizeCode(finding.rule_code)}
              {isPositive(finding.overcharge_delta) && (
                <span className="num text-critical">+{formatMoney(finding.overcharge_delta, currency)}</span>
              )}
            </button>
          ))}
        </div>
      )}

      {/* Helper subheader */}
      <div className="flex h-6 shrink-0 items-center gap-1.5 border-b border-line bg-well px-2.5 text-[10.5px] text-zinc-500">
        <MousePointerClick size={11} className="shrink-0 text-zinc-600" />
        <span className="truncate">
          Select any line item to highlight it on the document and view the mathematical proof below
        </span>
      </div>

      {/* Grid */}
      <div ref={scrollRef} className="relative min-h-0 flex-1 overflow-auto">
        <table className="w-full min-w-[780px] table-fixed border-separate border-spacing-0 text-[12px]">
          <thead className="sticky top-0 z-10 bg-panel">
            {table.getHeaderGroups().map((group) => (
              <tr key={group.id}>
                {group.headers.map((header) => {
                  const sorted = header.column.getIsSorted();
                  const right = align[header.id]?.includes("text-right");
                  return (
                    <th
                      key={header.id}
                      className={cn(
                        "h-8 border-b border-line px-2 text-[10.5px] font-medium tracking-wide whitespace-nowrap text-zinc-500 uppercase",
                        align[header.id],
                      )}
                      aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : "none"}
                    >
                      <button
                        type="button"
                        onClick={header.column.getToggleSortingHandler()}
                        title={HEADER_HINTS[header.id] ? `${HEADER_HINTS[header.id]} · click to sort` : "Click to sort"}
                        className={cn(
                          "inline-flex max-w-full items-center gap-1 hover:text-zinc-200",
                          right && "flex-row-reverse",
                          sorted && "text-zinc-200",
                        )}
                      >
                        <span
                          className={cn(
                            "truncate",
                            EMPHASISED_HINTS.has(header.id) &&
                              "underline decoration-zinc-600 decoration-dotted underline-offset-[3px]",
                          )}
                        >
                          {flexRender(header.column.columnDef.header, header.getContext())}
                        </span>
                        {sorted === "asc" ? (
                          <ArrowUp size={11} className="shrink-0" />
                        ) : sorted === "desc" ? (
                          <ArrowDown size={11} className="shrink-0" />
                        ) : (
                          <ArrowUpDown size={11} className="shrink-0 opacity-30" />
                        )}
                      </button>
                    </th>
                  );
                })}
              </tr>
            ))}
          </thead>
          <tbody>
            {visibleRows.map((row) => {
              const selected = row.original.id === selectedRowId;
              const tone = verdictTone(row.original.status);
              return (
                <tr
                  key={row.id}
                  data-row-id={row.original.id}
                  onClick={() => onSelectRow(row.original.id)}
                  aria-selected={selected}
                  className={cn(
                    "group cursor-pointer",
                    selected ? "bg-elevated" : "hover:bg-hover",
                  )}
                >
                  {row.getVisibleCells().map((cell, index) => (
                    <td
                      key={cell.id}
                      className={cn(
                        "h-10 border-b border-line/70 px-2 align-middle",
                        align[cell.column.id],
                        index === 0 && "relative",
                      )}
                    >
                      {index === 0 && selected && (
                        <span className="absolute inset-y-0 left-0 w-0.5" style={{ backgroundColor: tone.hex }} />
                      )}
                      {flexRender(cell.column.columnDef.cell, cell.getContext())}
                    </td>
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
        {visibleRows.length === 0 && (
          <div className="px-4 py-10 text-center text-[12px] text-zinc-600">
            {rows.length === 0 ? "This bill has no extracted line items." : "No lines match this filter."}
          </div>
        )}
      </div>

      <div className="flex h-7 shrink-0 items-center justify-between border-t border-line px-3 text-[10.5px] text-zinc-500">
        <span>
          <span className="num text-zinc-400">{visibleRows.length}</span> of{" "}
          <span className="num text-zinc-400">{rows.length}</span> lines
        </span>
        <span className="hidden sm:inline">
          <kbd className="num rounded-sm border border-line px-1 text-zinc-400">↑</kbd>{" "}
          <kbd className="num rounded-sm border border-line px-1 text-zinc-400">↓</kbd> step rows ·{" "}
          <kbd className="num rounded-sm border border-line px-1 text-zinc-400">[</kbd>{" "}
          <kbd className="num rounded-sm border border-line px-1 text-zinc-400">]</kbd> pages
        </span>
      </div>
    </div>
  );
}
