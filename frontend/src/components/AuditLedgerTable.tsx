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
import { ChevronDown, ChevronUp, Search, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type RefObject } from "react";

import {
  compareNullableDecimal,
  formatMoney,
  formatQuantity,
  isPositive,
  padLine,
  ruleLabel,
  severityTone,
} from "@/lib/format";
import type { LedgerRow } from "@/lib/ledger";
import { cn } from "@/lib/utils";
import type { RuleFindingOut, VerdictStatus } from "@/types/forensics";

type FilterKey = "ALL" | VerdictStatus;

const FILTERS: ReadonlyArray<{ key: FilterKey; label: string }> = [
  { key: "ALL", label: "All" },
  { key: "CRITICAL", label: "Critical" },
  { key: "WARNING", label: "Warnings" },
  { key: "VERIFIED", label: "Fair" },
  { key: "UNMATCHED", label: "Unlisted" },
];

/** 2px left status edge. Unlisted lines get none. */
const EDGE_HEX: Record<VerdictStatus, string> = {
  CRITICAL: "#E5484D",
  WARNING: "#E5A00D",
  VERIFIED: "#30A46C",
  UNMATCHED: "transparent",
};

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

const HEADER_HINTS: Readonly<Record<string, string>> = {
  line: "Line number as printed on the bill",
  description: "Text as printed on the bill; below it, the rate-schedule item it matched",
  qty: "Billed quantity",
  rate: "Price per unit the vendor charged",
  ceiling: "Maximum allowed rate per unit under the NPPA / CGHS / OEM schedule",
  total: "Line total as stated on the bill",
  overcharge: "Amount billed above the fair value for this line",
};

/** Column widths and alignment. The description column takes the remaining width. */
const COLUMN_CLASS: Record<string, string> = {
  line: "w-[52px] text-left",
  description: "text-left",
  qty: "w-[52px] text-right",
  rate: "w-[92px] text-right @[860px]:w-[96px]",
  // Narrow panes drop the ceiling: an above-ceiling rate is already red, and the drawer shows it.
  ceiling: "hidden w-[96px] text-right @[720px]:table-cell",
  total: "w-[100px] text-right @[860px]:w-[108px]",
  overcharge: "w-[100px] text-right @[860px]:w-[108px]",
};

function decimalSort(columnId: string) {
  return (a: Row<LedgerRow>, b: Row<LedgerRow>) =>
    compareNullableDecimal(a.getValue<string | null>(columnId), b.getValue<string | null>(columnId));
}

function normalise(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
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
    ...row.findings.map((finding) => `${finding.rule_code} ${ruleLabel(finding.rule_code)}`),
    `l${row.lineNumber}`,
    `#${padLine(row.lineNumber)}`,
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
        header: "Line",
        sortingFn: "basic",
        cell: ({ row }) => (
          <span className="num text-fg-3">
            {padLine(row.original.lineNumber)}
            {multiPage && <span className="text-fg-4"> p{row.original.pageNumber}</span>}
          </span>
        ),
      }),
      column.accessor((row) => row.item.raw_description.toLowerCase(), {
        id: "description",
        header: "Description",
        sortingFn: "alphanumeric",
        cell: ({ row }) => {
          const { item } = row.original;
          const reference = item.reference;
          const distinct = reference && normalise(reference.canonical_name) !== normalise(item.raw_description);
          return (
            <div className="min-w-0">
              <div className="truncate text-[13px] text-fg" title={item.raw_description}>
                {item.raw_description}
              </div>
              {!reference ? (
                <div className="truncate text-[11px] text-fg-3">Not in schedule</div>
              ) : distinct ? (
                <div className="truncate text-[11px] text-fg-3" title={`${reference.canonical_name} · ${reference.sku_code}`}>
                  {reference.canonical_name}
                </div>
              ) : null}
            </div>
          );
        },
      }),
      column.accessor((row) => row.item.quantity, {
        id: "qty",
        header: "Qty",
        sortingFn: decimalSort("qty"),
        cell: ({ getValue }) => <span className="num text-fg-2">{formatQuantity(getValue())}</span>,
      }),
      column.accessor((row) => row.item.unit_price, {
        id: "rate",
        header: "Rate",
        sortingFn: decimalSort("rate"),
        cell: ({ row, getValue }) => (
          <span className={cn("num", row.original.rateAboveCeiling ? "text-critical" : "text-fg")}>
            {formatMoney(getValue(), currency)}
          </span>
        ),
      }),
      column.accessor((row) => row.ceiling, {
        id: "ceiling",
        header: "Ceiling",
        sortingFn: decimalSort("ceiling"),
        cell: ({ getValue }) => <span className="num text-fg-2">{formatMoney(getValue(), currency)}</span>,
      }),
      column.accessor((row) => row.item.line_total, {
        id: "total",
        header: "Total",
        sortingFn: decimalSort("total"),
        cell: ({ getValue }) => <span className="num text-fg">{formatMoney(getValue(), currency)}</span>,
      }),
      column.accessor((row) => row.overcharge, {
        id: "overcharge",
        header: "Overcharge",
        sortingFn: decimalSort("overcharge"),
        cell: ({ getValue }) => {
          const value = getValue();
          return isPositive(value) ? (
            <span className="num text-critical">+{formatMoney(value, currency)}</span>
          ) : (
            <span className="num text-fg-4">—</span>
          );
        },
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
  const filtered = filter !== "ALL" || query.trim() !== "";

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

  const resetFilters = () => {
    setFilter("ALL");
    setQuery("");
  };

  return (
    <div className="@container flex h-full min-h-0 flex-col bg-canvas">
      {/* Filters, search, keyboard hint */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-line-subtle bg-raised px-3 py-2">
        <div className="flex items-center gap-3" role="tablist" aria-label="Filter lines">
          {FILTERS.map(({ key, label }) => {
            const active = filter === key;
            return (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setFilter(key)}
                className={cn(
                  "relative flex h-7 items-center gap-1.5 text-[12px] whitespace-nowrap transition-colors",
                  active ? "text-fg" : "text-fg-2 hover:text-fg",
                )}
              >
                {label}
                <span className={cn("num text-[11px]", active ? "text-fg-2" : "text-fg-3")}>{counts[key]}</span>
                {active && <span className="absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-fg" />}
              </button>
            );
          })}
        </div>
        <div className="flex items-center gap-3">
          <span className="hidden items-center gap-1 text-[11px] text-fg-3 @[680px]:flex">
            <kbd className="num">↑↓</kbd> row · <kbd className="num">[ ]</kbd> page
          </span>
          <div className="relative w-[180px] sm:w-[210px]">
            <Search size={12} className="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-fg-3" />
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
              placeholder="Search lines"
              className="h-7 w-full rounded border border-white/[0.08] bg-recessed pr-7 pl-7 text-[12px] text-fg transition-colors placeholder:text-fg-3 focus:border-line-strong focus:outline-none"
              aria-label="Search lines (/)"
            />
            {query ? (
              <button
                type="button"
                onClick={() => setQuery("")}
                className="absolute top-1/2 right-1 flex size-5 -translate-y-1/2 items-center justify-center rounded text-fg-3 hover:bg-hover hover:text-fg"
                aria-label="Clear search"
              >
                <X size={12} />
              </button>
            ) : (
              <kbd className="num pointer-events-none absolute top-1/2 right-1.5 -translate-y-1/2 rounded-sm border border-line px-1 text-[11px] leading-4 text-fg-3">
                /
              </kbd>
            )}
          </div>
        </div>
      </div>

      {/* Table */}
      <div ref={scrollRef} className="relative min-h-0 flex-1 overflow-auto">
        <table className="w-full min-w-[600px] table-fixed border-separate border-spacing-0 text-[13px]">
          <thead className="sticky top-0 z-10">
            {table.getHeaderGroups().map((group) => (
              <tr key={group.id}>
                {group.headers.map((header, index) => {
                  const sorted = header.column.getIsSorted();
                  const right = COLUMN_CLASS[header.id]?.includes("text-right");
                  return (
                    <th
                      key={header.id}
                      className={cn(
                        "h-8 border-b border-white/[0.08] bg-raised px-2 text-[11px] font-medium text-fg-2",
                        index === 0 && "pl-3",
                        COLUMN_CLASS[header.id],
                      )}
                      aria-sort={sorted === "asc" ? "ascending" : sorted === "desc" ? "descending" : "none"}
                    >
                      <button
                        type="button"
                        onClick={header.column.getToggleSortingHandler()}
                        title={HEADER_HINTS[header.id]}
                        className={cn(
                          "group/sort inline-flex items-center gap-0.5 transition-colors hover:text-fg",
                          right && "flex-row-reverse",
                          sorted && "text-fg",
                        )}
                      >
                        {flexRender(header.column.columnDef.header, header.getContext())}
                        {sorted === "desc" ? (
                          <ChevronDown size={12} className="shrink-0" />
                        ) : (
                          <ChevronUp
                            size={12}
                            className={cn("shrink-0", !sorted && "opacity-0 group-hover/sort:opacity-60")}
                          />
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
              const cells = row.getVisibleCells();
              return (
                <tr
                  key={row.id}
                  data-row-id={row.original.id}
                  onClick={() => onSelectRow(row.original.id)}
                  aria-selected={selected}
                  className={cn("cursor-pointer transition-colors", selected ? "bg-selected" : "hover:bg-hover")}
                >
                  {cells.map((cell, index) => (
                    <td
                      key={cell.id}
                      className={cn(
                        "h-10 border-b border-white/[0.05] px-2 py-1.5 align-middle",
                        COLUMN_CLASS[cell.column.id],
                        index === 0 && "relative pl-3",
                        selected && "shadow-[inset_0_1px_0_0_rgba(255,255,255,0.08),inset_0_-1px_0_0_rgba(255,255,255,0.08)]",
                      )}
                    >
                      {index === 0 && (
                        <span
                          className="absolute inset-y-0 left-0 w-0.5"
                          style={{ backgroundColor: EDGE_HEX[row.original.status] }}
                          aria-hidden="true"
                        />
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
          <div className="flex flex-col items-center gap-1 px-4 py-12 text-center text-[12px] text-fg-2">
            {rows.length === 0 ? (
              "No line items were found on this bill."
            ) : (
              <>
                No lines match your filter
                {filtered && (
                  <button type="button" onClick={resetFilters} className="text-fg underline-offset-2 hover:underline">
                    Reset filters
                  </button>
                )}
              </>
            )}
          </div>
        )}

        {documentFindings.length > 0 && (
          <section aria-label="Document-level discrepancies" className="min-w-[600px]">
            <h3 className="h-8 border-b border-white/[0.08] bg-raised px-3 text-[11px] leading-8 font-medium text-fg-2">
              Document-Level Discrepancies
            </h3>
            <ul>
              {documentFindings.map((finding, index) => {
                const selected = selectedFindingIndex === index;
                const tone = severityTone(finding.severity);
                return (
                  <li key={finding.id ?? `${finding.rule_code}-${index}`}>
                    <button
                      type="button"
                      onClick={() => onSelectDocumentFinding(index)}
                      aria-pressed={selected}
                      className={cn(
                        "relative flex h-10 w-full items-center justify-between gap-3 border-b border-white/[0.05] pr-2 pl-3 text-left transition-colors",
                        selected
                          ? "bg-selected shadow-[inset_0_1px_0_0_rgba(255,255,255,0.08),inset_0_-1px_0_0_rgba(255,255,255,0.08)]"
                          : "hover:bg-hover",
                      )}
                    >
                      <span className="absolute inset-y-0 left-0 w-0.5" style={{ backgroundColor: tone.hex }} aria-hidden="true" />
                      <span className="min-w-0 truncate text-[13px] text-fg">
                        {ruleLabel(finding.rule_code)}
                        <span className="text-fg-3"> · whole bill</span>
                      </span>
                      {isPositive(finding.overcharge_delta) ? (
                        <span className="num shrink-0 text-critical">+{formatMoney(finding.overcharge_delta, currency)}</span>
                      ) : (
                        <span className="num shrink-0 text-fg-4">—</span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>
    </div>
  );
}

