"use client";

import {
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  LoaderCircle,
  MousePointerClick,
  MoveHorizontal,
  RotateCcw,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { getOriginalFileUrl, getPageImageUrl } from "@/lib/api";
import { formatMoney, isPositive, padLine, verdictTone, VERDICT_RANK } from "@/lib/format";
import type { LedgerRow } from "@/lib/ledger";
import { cn } from "@/lib/utils";
import type { VerdictStatus } from "@/types/forensics";

/** Pages are rendered server-side at 180 DPI; 100 % zoom shows them at physical size (96 CSS px/in). */
const RENDER_DPI = 180;
const CSS_PX_PER_IMAGE_PX = 96 / RENDER_DPI;
const ZOOM_STEPS = [50, 75, 100, 125, 150, 175, 200, 225, 250] as const;
const MIN_ZOOM = 50;
const MAX_ZOOM = 250;
/** Small outset so strokes do not sit on top of the glyphs they outline. */
const BOX_PAD = 0.0025;

/** Legend copy for the receipt overlay. The colours come from `verdictTone`, so they always match the boxes. */
const LEGEND: ReadonlyArray<{ status: VerdictStatus; label: string; hint: string }> = [
  { status: "CRITICAL", label: "Overcharge / Error", hint: "Red: priced above the ceiling, billed twice, extra stay days, or a total that does not add up" },
  { status: "WARNING", label: "Tax / Unbundled", hint: "Amber: GST slab anomaly or a consumable billed on top of a package" },
  { status: "VERIFIED", label: "Verified fair", hint: "Green: matched to the catalogue and within the allowed rate" },
  { status: "UNMATCHED", label: "Uncataloged", hint: "Gray: no reference catalogue match, so no ceiling to check against" },
];

interface DocumentInspectorProps {
  jobId: string;
  totalPages: number;
  page: number;
  onPageChange: (page: number) => void;
  rows: LedgerRow[];
  selectedRowId: string | null;
  onSelectRow: (rowId: string) => void;
  currency: string;
}

/** Load result for one specific image URL; anything else means that URL is still loading. */
interface ImageLoadResult {
  src: string;
  outcome: "ready" | "error";
  width: number;
  height: number;
}

export function DocumentInspector({
  jobId,
  totalPages,
  page,
  onPageChange,
  rows,
  selectedRowId,
  onSelectRow,
  currency,
}: DocumentInspectorProps) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const sheetRef = useRef<HTMLDivElement>(null);
  const [viewportWidth, setViewportWidth] = useState(0);
  const [loadResult, setLoadResult] = useState<ImageLoadResult | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [fitWidth, setFitWidth] = useState(true);
  const [zoom, setZoom] = useState(100);
  const [hoveredId, setHoveredId] = useState<string | null>(null);

  const src = `${getPageImageUrl(jobId, page)}${reloadKey ? `?r=${reloadKey}` : ""}`;

  // Derived from the URL rather than reset in an effect: a cached page can fire `load`
  // before a post-commit reset would run, which would leave the spinner up forever.
  const current = loadResult?.src === src ? loadResult : null;
  const imageState = current?.outcome ?? "loading";
  const natural = current?.outcome === "ready" ? current : null;

  const markLoaded = useCallback(
    (image: HTMLImageElement) => {
      if (image.naturalWidth > 0) {
        setLoadResult({ src, outcome: "ready", width: image.naturalWidth, height: image.naturalHeight });
      }
    },
    [src],
  );

  // An image already complete when mounted (memory cache) still counts as loaded.
  const imageRef = useCallback(
    (image: HTMLImageElement | null) => {
      if (image?.complete) markLoaded(image);
    },
    [markLoaded],
  );

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (entry) setViewportWidth(entry.contentRect.width);
    });
    observer.observe(viewport);
    return () => observer.disconnect();
  }, []);

  const fitPixels = Math.max(160, viewportWidth - 32);
  const physicalWidth = natural ? natural.width * CSS_PX_PER_IMAGE_PX : null;
  const displayWidth = fitWidth || physicalWidth === null ? fitPixels : (physicalWidth * zoom) / 100;
  const effectiveZoom = physicalWidth ? Math.round((displayWidth / physicalWidth) * 100) : zoom;

  const stepZoom = useCallback(
    (direction: 1 | -1) => {
      const current = fitWidth ? effectiveZoom : zoom;
      const next =
        direction > 0
          ? (ZOOM_STEPS.find((step) => step > current) ?? MAX_ZOOM)
          : ([...ZOOM_STEPS].reverse().find((step) => step < current) ?? MIN_ZOOM);
      setFitWidth(false);
      setZoom(next);
    },
    [effectiveZoom, fitWidth, zoom],
  );

  const pageRows = useMemo(
    () =>
      rows
        .filter((row) => row.pageNumber === page && row.item.bbox)
        // Draw the most severe last so it sits on top where boxes overlap.
        .sort((a, b) => VERDICT_RANK[b.status] - VERDICT_RANK[a.status]),
    [rows, page],
  );
  const unplacedCount = useMemo(
    () => rows.filter((row) => row.pageNumber === page && !row.item.bbox).length,
    [rows, page],
  );
  const statusCounts = useMemo(() => {
    const counts: Record<VerdictStatus, number> = { CRITICAL: 0, WARNING: 0, VERIFIED: 0, UNMATCHED: 0 };
    for (const row of pageRows) counts[row.status] += 1;
    return counts;
  }, [pageRows]);

  const selectedRow = rows.find((row) => row.id === selectedRowId) ?? null;
  const selectedOnPage = selectedRow && selectedRow.pageNumber === page && selectedRow.item.bbox ? selectedRow : null;

  // Centre the selected box. Computed scroll on the inspector's own viewport (rather than
  // element.scrollIntoView) so no ancestor pane ever gets scrolled by accident.
  useEffect(() => {
    const viewport = viewportRef.current;
    const sheet = sheetRef.current;
    const bbox = selectedOnPage?.item.bbox;
    if (!viewport || !sheet || !bbox || imageState !== "ready") return;
    const frame = requestAnimationFrame(() => {
      const sheetRect = sheet.getBoundingClientRect();
      const viewportRect = viewport.getBoundingClientRect();
      const sheetLeft = sheetRect.left - viewportRect.left + viewport.scrollLeft;
      const sheetTop = sheetRect.top - viewportRect.top + viewport.scrollTop;
      const centreX = sheetLeft + ((bbox.x1 + bbox.x2) / 2) * sheetRect.width;
      const centreY = sheetTop + ((bbox.y1 + bbox.y2) / 2) * sheetRect.height;
      viewport.scrollTo({
        left: Math.max(0, centreX - viewport.clientWidth / 2),
        top: Math.max(0, centreY - viewport.clientHeight / 2),
        behavior: "smooth",
      });
    });
    return () => cancelAnimationFrame(frame);
  }, [selectedOnPage, imageState, displayWidth]);

  const labelRow = (hoveredId ? pageRows.find((row) => row.id === hoveredId) : null) ?? selectedOnPage;

  return (
    <div className="flex h-full min-h-0 flex-col bg-canvas">
      {/* Toolbar */}
      <div className="flex h-9 shrink-0 items-center gap-1 border-b border-line bg-panel px-2">
        <span className="pr-2 pl-1 text-[11px] font-medium tracking-[0.12em] text-zinc-500">DOCUMENT</span>
        <div className="h-4 w-px bg-line" />
        <button
          type="button"
          onClick={() => stepZoom(-1)}
          disabled={!fitWidth && zoom <= MIN_ZOOM}
          className="rounded p-1 text-zinc-400 hover:bg-hover hover:text-zinc-100 disabled:opacity-30"
          aria-label="Zoom out"
          title="Zoom out"
        >
          <ZoomOut size={14} />
        </button>
        <span className="num w-11 text-center text-[11.5px] text-zinc-300">{effectiveZoom}%</span>
        <button
          type="button"
          onClick={() => stepZoom(1)}
          disabled={!fitWidth && zoom >= MAX_ZOOM}
          className="rounded p-1 text-zinc-400 hover:bg-hover hover:text-zinc-100 disabled:opacity-30"
          aria-label="Zoom in"
          title="Zoom in"
        >
          <ZoomIn size={14} />
        </button>
        <button
          type="button"
          onClick={() => setFitWidth((value) => !value)}
          className={cn(
            "ml-1 flex h-6 items-center gap-1 rounded border px-1.5 text-[11px]",
            fitWidth
              ? "border-line-strong bg-elevated text-zinc-100"
              : "border-line text-zinc-400 hover:bg-hover hover:text-zinc-100",
          )}
          aria-pressed={fitWidth}
          title="Fit page to pane width"
        >
          <MoveHorizontal size={12} /> Fit
        </button>

        <div className="ml-auto flex items-center gap-1">
          <button
            type="button"
            onClick={() => onPageChange(page - 1)}
            disabled={page <= 1}
            className="rounded p-1 text-zinc-400 hover:bg-hover hover:text-zinc-100 disabled:opacity-30"
            aria-label="Previous page"
            title="Previous page  ["
          >
            <ChevronLeft size={14} />
          </button>
          <span className="num min-w-12 text-center text-[11.5px] text-zinc-300">
            {page} <span className="text-zinc-600">/</span> {totalPages}
          </span>
          <button
            type="button"
            onClick={() => onPageChange(page + 1)}
            disabled={page >= totalPages}
            className="rounded p-1 text-zinc-400 hover:bg-hover hover:text-zinc-100 disabled:opacity-30"
            aria-label="Next page"
            title="Next page  ]"
          >
            <ChevronRight size={14} />
          </button>
          <div className="mx-1 h-4 w-px bg-line" />
          <a
            href={getOriginalFileUrl(jobId)}
            target="_blank"
            rel="noreferrer"
            className="rounded p-1 text-zinc-400 hover:bg-hover hover:text-zinc-100"
            aria-label="Open original document"
            title="Open original document"
          >
            <ExternalLink size={13} />
          </a>
        </div>
      </div>

      {/* Interaction hint: generic until a line is picked, then names the selection. */}
      <div className="flex h-6 shrink-0 items-center gap-1.5 border-b border-line bg-well px-2.5 text-[10.5px] text-zinc-500">
        <MousePointerClick size={11} className="shrink-0 text-zinc-600" />
        {selectedRow ? (
          <span className="truncate">
            <span className="num text-zinc-300">L{padLine(selectedRow.lineNumber)}</span> selected
            {selectedRow.pageNumber !== page && (
              <>
                {" "}
                · on page <span className="num text-zinc-300">{selectedRow.pageNumber}</span>
              </>
            )}
            {selectedRow.pageNumber === page && !selectedRow.item.bbox && " · no coordinates on this page"}
            {" "}· proof below the ledger ·{" "}
            <kbd className="num rounded-sm border border-line px-1 text-zinc-400">Esc</kbd> to clear
          </span>
        ) : (
          <span className="truncate">
            Click any highlighted box on the receipt or select a row on the right to inspect
          </span>
        )}
      </div>

      {/* Viewport */}
      <div ref={viewportRef} className="relative min-h-0 flex-1 overflow-auto">
        <div className="flex min-h-full min-w-max justify-center p-4">
          <div
            ref={sheetRef}
            className={cn(
              "relative h-fit shrink-0 rounded-sm bg-white shadow-[0_0_0_1px_#27272a,0_12px_32px_rgba(0,0,0,0.55)]",
              imageState !== "ready" && "min-h-64 bg-panel",
            )}
            style={{ width: displayWidth }}
          >
            <img
              key={src}
              src={src}
              alt={`Page ${page} of ${totalPages}`}
              draggable={false}
              className={cn("block h-auto w-full select-none", imageState !== "ready" && "opacity-0")}
              ref={imageRef}
              onLoad={(event) => markLoaded(event.currentTarget)}
              onError={() => setLoadResult({ src, outcome: "error", width: 0, height: 0 })}
            />

            {imageState === "ready" && (
              <svg
                className="pointer-events-none absolute inset-0 size-full"
                viewBox="0 0 1 1"
                preserveAspectRatio="none"
                aria-label="Line item bounding boxes"
              >
                {pageRows.map((row) => {
                  const box = row.item.bbox;
                  if (!box) return null;
                  const tone = verdictTone(row.status);
                  const selected = row.id === selectedRowId;
                  const hovered = row.id === hoveredId;
                  const x = Math.max(0, box.x1 - BOX_PAD);
                  const y = Math.max(0, box.y1 - BOX_PAD);
                  const width = Math.min(1, box.x2 + BOX_PAD) - x;
                  const height = Math.min(1, box.y2 + BOX_PAD) - y;
                  return (
                    <rect
                      key={row.id}
                      x={x}
                      y={y}
                      width={width}
                      height={height}
                      fill={tone.hex}
                      fillOpacity={selected ? 0.16 : hovered ? 0.12 : 0.06}
                      stroke={tone.hex}
                      strokeOpacity={selected || hovered ? 1 : 0.7}
                      strokeWidth={selected ? 2 : 1}
                      vectorEffect="non-scaling-stroke"
                      className={cn("pointer-events-auto cursor-pointer", selected && "bbox-pulse")}
                      onClick={() => onSelectRow(row.id)}
                      onPointerEnter={() => setHoveredId(row.id)}
                      onPointerLeave={() => setHoveredId((current) => (current === row.id ? null : current))}
                    >
                      <title>{`Line ${row.lineNumber}: ${row.item.raw_description}`}</title>
                    </rect>
                  );
                })}
              </svg>
            )}

            {imageState === "ready" && labelRow?.item.bbox && (
              // Line tag in the page margin, left of the box, so it never covers bill text.
              <div
                className="pointer-events-none absolute z-10 -translate-x-full -translate-y-1/2 pr-1"
                style={{
                  left: `${Math.max(0, labelRow.item.bbox.x1 - BOX_PAD) * 100}%`,
                  top: `${((labelRow.item.bbox.y1 + labelRow.item.bbox.y2) / 2) * 100}%`,
                }}
                title={
                  isPositive(labelRow.overcharge)
                    ? `Overcharge +${formatMoney(labelRow.overcharge, currency)}`
                    : undefined
                }
              >
                <div
                  className="num rounded-sm px-1 text-[10px] leading-4 whitespace-nowrap text-white"
                  style={{ backgroundColor: verdictTone(labelRow.status).hex }}
                >
                  L{padLine(labelRow.lineNumber)}
                </div>
              </div>
            )}

            {imageState === "loading" && (
              <div className="absolute inset-0 flex min-h-64 items-center justify-center bg-panel text-zinc-500">
                <LoaderCircle size={16} className="animate-spin" />
              </div>
            )}
            {imageState === "error" && (
              <div className="flex min-h-64 flex-col items-center justify-center gap-2 bg-panel text-[12px] text-zinc-400">
                Page {page} could not be rendered.
                <button
                  type="button"
                  onClick={() => setReloadKey((value) => value + 1)}
                  className="flex items-center gap-1.5 rounded border border-line px-2 py-1 text-zinc-300 hover:bg-hover"
                >
                  <RotateCcw size={12} /> Retry
                </button>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Legend: what each box colour on the receipt means, with this page's counts. */}
      <div
        className="flex min-h-7 shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-t border-line bg-panel px-3 py-1 text-[10.5px] text-zinc-500"
        aria-label="Bounding box colour legend"
      >
        <span className="font-medium tracking-[0.12em] text-zinc-600">BOXES</span>
        {LEGEND.map(({ status, label, hint }) => (
          <span key={status} className="flex items-center gap-1.5" title={hint}>
            <span
              className="size-2 rounded-[2px] border"
              style={{ borderColor: verdictTone(status).hex, backgroundColor: `${verdictTone(status).hex}26` }}
            />
            {label}
            <span className="num text-zinc-400">{statusCounts[status]}</span>
          </span>
        ))}
        {unplacedCount > 0 && (
          <span className="ml-auto">
            <span className="num text-zinc-400">{unplacedCount}</span> line{unplacedCount === 1 ? "" : "s"} without coordinates
          </span>
        )}
      </div>
    </div>
  );
}
