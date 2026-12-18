"use client";

import { ChevronLeft, ChevronRight, Eye, EyeOff, RotateCcw, ZoomIn, ZoomOut } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { getPageImageUrl } from "@/lib/api";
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
/** Above this many page heights from the top, the line tag sits above its box; else inside. */
const TAG_FLIP_Y = 0.04;

/** Legend for the overlay. Colours come from `verdictTone`, so they always match the boxes. */
const LEGEND: ReadonlyArray<{ status: VerdictStatus; label: string; hint: string }> = [
  { status: "CRITICAL", label: "Critical", hint: "Above the ceiling price, billed twice, extra stay days, or a total that does not add up" },
  { status: "WARNING", label: "Warning", hint: "Wrong GST slab, or a consumable billed on top of a package" },
  { status: "VERIFIED", label: "Fair", hint: "Matched to a rate schedule and within the allowed rate" },
  { status: "UNMATCHED", label: "Unlisted", hint: "Not in any rate schedule, so there is no ceiling to check against" },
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

function DockButton({
  onClick,
  disabled,
  label,
  pressed,
  children,
}: {
  onClick: () => void;
  disabled?: boolean;
  label: string;
  pressed?: boolean;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      aria-label={label}
      aria-pressed={pressed}
      title={label}
      className={cn(
        "flex h-6 min-w-6 items-center justify-center gap-1 rounded px-1 text-[12px] text-fg-2 transition-colors hover:bg-hover hover:text-fg disabled:opacity-30 disabled:hover:bg-transparent",
        pressed && "text-fg",
      )}
    >
      {children}
    </button>
  );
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
  const [showBoxes, setShowBoxes] = useState(true);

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

  const fitPixels = Math.max(160, viewportWidth - 48);
  const physicalWidth = natural ? natural.width * CSS_PX_PER_IMAGE_PX : null;
  const displayWidth = fitWidth || physicalWidth === null ? fitPixels : (physicalWidth * zoom) / 100;
  const displayHeight = natural ? (displayWidth * natural.height) / natural.width : 0;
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
  const overlayVisible = showBoxes && imageState === "ready";

  const tagBelowTop = labelRow?.item.bbox ? labelRow.item.bbox.y1 < TAG_FLIP_Y : false;

  return (
    <div className="@container flex h-full min-h-0 flex-col bg-recessed">
      {/* Legend + hint */}
      <div className="flex h-9 shrink-0 items-center justify-between gap-3 border-b border-line-subtle bg-chrome px-3 text-[11px]">
        <ul className="flex min-w-0 items-center gap-3 overflow-hidden" aria-label="Box colour legend">
          {LEGEND.map(({ status, label, hint }) => (
            <li key={status} className="flex shrink-0 items-center gap-1.5 text-fg-2" title={hint}>
              <span className="size-1.5 rounded-full" style={{ backgroundColor: verdictTone(status).hex }} />
              {label}
              <span className="num text-fg-3">{statusCounts[status]}</span>
            </li>
          ))}
        </ul>
        <span className="hidden shrink-0 text-fg-3 @[440px]:inline">
          {unplacedCount > 0 ? (
            <>
              <span className="num">{unplacedCount}</span> line{unplacedCount === 1 ? "" : "s"} not located
            </>
          ) : (
            "Click box to inspect"
          )}
        </span>
      </div>

      {/* Stage: the page sits on a dark recessed stage; the dock floats over it */}
      <div className="relative min-h-0 flex-1">
        <div ref={viewportRef} className="absolute inset-0 overflow-auto">
          <div className="flex min-h-full min-w-max items-start justify-center p-6 pb-16">
            <div
              ref={sheetRef}
              className={cn(
                "relative h-fit shrink-0 bg-white shadow-[0_16px_48px_rgba(0,0,0,0.65)] ring-1 ring-white/[0.08]",
                imageState !== "ready" && "aspect-[1/1.414] bg-surface",
              )}
              style={{ width: displayWidth }}
            >
              <img
                key={src}
                src={src}
                alt={`Page ${page} of ${totalPages}`}
                draggable={false}
                className={cn("block h-auto w-full select-none", imageState !== "ready" && "hidden")}
                ref={imageRef}
                onLoad={(event) => markLoaded(event.currentTarget)}
                onError={() => setLoadResult({ src, outcome: "error", width: 0, height: 0 })}
              />

              {overlayVisible && (
                <svg
                  className="pointer-events-none absolute inset-0 size-full"
                  viewBox="0 0 1 1"
                  preserveAspectRatio="none"
                  aria-label="Line item boxes"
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
                        fillOpacity={selected ? 0.12 : hovered ? 0.1 : 0.04}
                        stroke={tone.hex}
                        strokeOpacity={selected || hovered ? 1 : 0.55}
                        strokeWidth={selected ? 2 : hovered ? 1.5 : 1}
                        vectorEffect="non-scaling-stroke"
                        className="pointer-events-auto cursor-pointer"
                        onClick={() => onSelectRow(row.id)}
                        onPointerEnter={() => setHoveredId(row.id)}
                        onPointerLeave={() => setHoveredId((current) => (current === row.id ? null : current))}
                      >
                        <title>{`#${padLine(row.lineNumber)} · ${tone.label}${
                          isPositive(row.overcharge) ? ` · +${formatMoney(row.overcharge, currency)}` : ""
                        }\n${row.item.raw_description}`}</title>
                      </rect>
                    );
                  })}
                </svg>
              )}

              {overlayVisible && labelRow?.item.bbox && (
                <div
                  className="pointer-events-none absolute z-10"
                  style={{
                    left: `${Math.max(0, labelRow.item.bbox.x1 - BOX_PAD) * 100}%`,
                    top: `${Math.max(0, labelRow.item.bbox.y1 - BOX_PAD) * 100}%`,
                    transform: tagBelowTop ? "translate(2px, 2px)" : "translateY(calc(-100% - 3px))",
                  }}
                >
                  <div
                    className="num flex items-center gap-1 rounded-sm border bg-surface px-1 text-[11px] leading-4 whitespace-nowrap text-fg shadow-[0_2px_6px_rgba(0,0,0,0.35)]"
                    style={{ borderColor: verdictTone(labelRow.status).hex }}
                  >
                    <span className="size-1.5 rounded-full" style={{ backgroundColor: verdictTone(labelRow.status).hex }} />
                    #{padLine(labelRow.lineNumber)}
                  </div>
                </div>
              )}

              {imageState === "loading" && (
                <div className="absolute inset-0 flex flex-col gap-3 p-[8%]" aria-label="Loading page">
                  <span className="h-3 w-1/2 rounded-sm bg-white/[0.06]" />
                  <span className="h-2 w-1/3 rounded-sm bg-white/[0.04]" />
                  <span className="mt-6 h-2 w-full rounded-sm bg-white/[0.04]" />
                  <span className="h-2 w-full rounded-sm bg-white/[0.04]" />
                  <span className="h-2 w-5/6 rounded-sm bg-white/[0.04]" />
                  <span className="h-2 w-full rounded-sm bg-white/[0.04]" />
                </div>
              )}
              {imageState === "error" && (
                <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 text-[12px] text-fg-2">
                  Page {page} could not be displayed.
                  <button
                    type="button"
                    onClick={() => setReloadKey((value) => value + 1)}
                    className="flex h-7 items-center gap-1.5 rounded border border-line px-2.5 text-fg transition-colors hover:border-line-strong hover:bg-hover"
                  >
                    <RotateCcw size={12} /> Retry
                  </button>
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Floating control dock */}
        <div
          role="toolbar"
          aria-label="Document controls"
          className="absolute bottom-3 left-1/2 z-20 flex h-8 max-w-[calc(100%-16px)] -translate-x-1/2 items-center gap-0.5 overflow-x-auto rounded-md border border-white/[0.12] bg-surface/95 px-1.5 shadow-lg"
        >
          <DockButton onClick={() => stepZoom(-1)} disabled={!fitWidth && zoom <= MIN_ZOOM} label="Zoom out">
            <ZoomOut size={14} />
          </DockButton>
          <button
            type="button"
            onClick={() => {
              setFitWidth(false);
              setZoom(100);
            }}
            className="num h-6 w-11 shrink-0 rounded text-center text-[11.5px] text-fg transition-colors hover:bg-hover"
            title="Actual size (100%)"
          >
            {effectiveZoom}%
          </button>
          <DockButton onClick={() => stepZoom(1)} disabled={!fitWidth && zoom >= MAX_ZOOM} label="Zoom in">
            <ZoomIn size={14} />
          </DockButton>
          <DockButton onClick={() => setFitWidth((value) => !value)} pressed={fitWidth} label="Fit page to width">
            <span className="px-0.5">Fit</span>
          </DockButton>
          <span className="mx-1 h-4 w-px shrink-0 bg-white/[0.1]" />
          <DockButton
            onClick={() => setShowBoxes((value) => !value)}
            pressed={showBoxes}
            label={showBoxes ? "Hide boxes" : "Show boxes"}
          >
            {showBoxes ? <Eye size={14} /> : <EyeOff size={14} />}
          </DockButton>
          <span className="mx-1 h-4 w-px shrink-0 bg-white/[0.1]" />
          <DockButton onClick={() => onPageChange(page - 1)} disabled={page <= 1} label="Previous page ( [ )">
            <ChevronLeft size={14} />
          </DockButton>
          <span className="num shrink-0 px-1 text-[11.5px] whitespace-nowrap text-fg-2">
            <span className="text-fg">{page}</span> / {totalPages}
          </span>
          <DockButton onClick={() => onPageChange(page + 1)} disabled={page >= totalPages} label="Next page ( ] )">
            <ChevronRight size={14} />
          </DockButton>
        </div>
      </div>
    </div>
  );
}
