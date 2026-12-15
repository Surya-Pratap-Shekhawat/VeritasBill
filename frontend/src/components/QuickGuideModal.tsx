"use client";

import { CircleHelp, X } from "lucide-react";
import { useEffect, useRef, type KeyboardEvent } from "react";

import { cn } from "@/lib/utils";

interface QuickGuideModalProps {
  onClose: () => void;
}

const PIPELINE: ReadonlyArray<{ step: string; title: string; detail: string }> = [
  {
    step: "01",
    title: "OCR & Extraction",
    detail:
      "Digital PDFs are read from their text layer, and scans and photos by RapidOCR. Every line keeps its bounding box. An LLM may structure the text but never judges it.",
  },
  {
    step: "02",
    title: "Hybrid RRF Resolver",
    detail:
      "pg_trgm and pgvector each rank the catalogue, and Reciprocal Rank Fusion, Σ 1 / (60 + rank), picks the reference item. Dosage conflicts are penalised.",
  },
  {
    step: "03",
    title: "Deterministic Rules",
    detail:
      "Seven checks in Python Decimal (ROUND_HALF_UP to 0.01). Each finding can be reproduced from database state alone.",
  },
  {
    step: "04",
    title: "Dispute Dossier",
    detail:
      "The findings are compiled into a dispute notice that cites the regulatory source of every ceiling, ready to copy or download as Markdown.",
  },
];

type Severity = "critical" | "warning";

/** The seven rules in `backend/app/forensics/rules.py`, with the severity each one emits. */
const RULES: ReadonlyArray<{ code: string; severity: Severity; catches: string }> = [
  {
    code: "PRICE_CEILING_EXCEEDED",
    severity: "critical",
    catches: "Unit price above the NPPA / CGHS / OEM ceiling, scaled to the billed pack size.",
  },
  { code: "DUPLICATE_CHARGE", severity: "critical", catches: "The same charge billed more than once." },
  {
    code: "DURATION_ANOMALY",
    severity: "critical",
    catches: "More room or ICU days billed than the admission lasted.",
  },
  {
    code: "ARITHMETIC_MISMATCH",
    severity: "critical",
    catches: "A line total larger than qty × rate (+ tax), under either billing convention.",
  },
  {
    code: "GRAND_TOTAL_MISMATCH",
    severity: "critical",
    catches: "A grand total padded above the sum of the line totals.",
  },
  {
    code: "TAX_SLAB_VIOLATION",
    severity: "warning",
    catches: "A GST rate other than the item's statutory slab, such as 18% on exempt tests.",
  },
  {
    code: "UNBUNDLED_CONSUMABLE",
    severity: "warning",
    catches: "Routine consumables (gloves, syringes, gauze) billed on top of procedure or room charges.",
  },
];

const SHORTCUTS: ReadonlyArray<readonly [string, string]> = [
  ["↑ / ↓", "Previous / next ledger row"],
  ["[ / ]", "Previous / next document page"],
  ["Ctrl / ⌘ K", "Command palette: cases, samples, views"],
  ["/", "Focus ledger search"],
  ["U", "Upload a bill"],
  ["Esc", "Clear selection · close dialogs"],
  ["?", "Open / close this guide"],
];

function SectionTitle({ index, children }: { index: string; children: string }) {
  return (
    <h3 className="mb-2 flex items-center gap-2 text-[11px] font-medium tracking-[0.12em] text-zinc-500 uppercase">
      <span className="num text-zinc-600">{index}</span>
      {children}
      <span className="h-px flex-1 bg-line" />
    </h3>
  );
}

/**
 * Workstation quick reference: the pipeline, the seven rules and the keyboard map.
 * The page's global key handler closes it on Esc or `?`; this component traps Tab
 * focus, focuses Close on open, and gives focus back when it closes.
 */
export function QuickGuideModal({ onClose }: QuickGuideModalProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    return () => previous?.focus();
  }, []);

  const trapFocus = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Tab" || !dialogRef.current) return;
    const focusable = Array.from(
      dialogRef.current.querySelectorAll<HTMLElement>('button, [href], [tabindex]:not([tabindex="-1"])'),
    );
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (!first || !last) return;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  return (
    <div
      className="overlay-in fixed inset-0 z-[60] flex items-start justify-center bg-black/60 p-4 pt-[6vh]"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="quick-guide-title"
        onKeyDown={trapFocus}
        className="palette-in inset-hairline flex max-h-[88vh] w-full max-w-[820px] flex-col overflow-hidden rounded-md border border-line-strong bg-surface shadow-[0_24px_64px_rgba(0,0,0,0.65)]"
      >
        <div className="flex h-10 shrink-0 items-center gap-2 border-b border-line px-3">
          <CircleHelp size={14} className="text-zinc-500" />
          <h2 id="quick-guide-title" className="text-[11px] font-medium tracking-[0.12em] text-zinc-300">
            WORKSTATION QUICK REFERENCE
          </h2>
          <kbd className="num ml-auto rounded-sm border border-line bg-canvas px-1 text-[10px] text-zinc-500">Esc</kbd>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            className="rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200 focus-visible:bg-hover focus-visible:text-zinc-200 focus-visible:outline-none"
            aria-label="Close quick reference"
          >
            <X size={14} />
          </button>
        </div>

        <div className="flex min-h-0 flex-col gap-5 overflow-y-auto p-4" tabIndex={0} aria-label="Guide content">
          <section>
            <SectionTitle index="1">How an audit runs</SectionTitle>
            <ol className="grid grid-cols-1 gap-px overflow-hidden rounded border border-line bg-line sm:grid-cols-4">
              {PIPELINE.map(({ step, title, detail }, index) => (
                <li key={step} className="relative flex flex-col gap-1 bg-panel px-3 py-2.5">
                  <span className="flex items-center gap-1.5">
                    <span className="num text-[11px] text-zinc-600">{step}</span>
                    <span className="text-[12px] font-medium text-zinc-100">{title}</span>
                    {index < PIPELINE.length - 1 && (
                      <span aria-hidden="true" className="num ml-auto hidden text-[11px] text-zinc-700 sm:inline">
                        →
                      </span>
                    )}
                  </span>
                  <span className="text-[11px] leading-snug text-zinc-500">{detail}</span>
                </li>
              ))}
            </ol>
          </section>

          <section>
            <SectionTitle index="2">What the 7 forensic rules catch</SectionTitle>
            <div className="overflow-hidden rounded border border-line">
              <table className="w-full border-collapse text-[11.5px]">
                <tbody>
                  {RULES.map(({ code, severity, catches }) => (
                    <tr key={code} className="border-b border-line/70 bg-panel last:border-b-0 hover:bg-hover">
                      <td className="w-[1%] py-1.5 pr-2 pl-3 align-top">
                        <span
                          className={cn(
                            "mt-[5px] block size-1.5 rounded-full",
                            severity === "critical" ? "bg-critical" : "bg-warning",
                          )}
                          aria-label={severity === "critical" ? "Critical" : "Warning"}
                        />
                      </td>
                      <td className="num w-[1%] py-1.5 pr-4 align-top text-[11px] whitespace-nowrap text-zinc-300">
                        {code}
                      </td>
                      <td className="py-1.5 pr-3 align-top text-zinc-400">{catches}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="mt-1.5 flex items-center gap-3 text-[10.5px] text-zinc-600">
              <span className="flex items-center gap-1">
                <span className="size-1.5 rounded-full bg-critical" /> Critical
              </span>
              <span className="flex items-center gap-1">
                <span className="size-1.5 rounded-full bg-warning" /> Warning
              </span>
              <span>Any rule with a priced excess adds to the recoverable overcharge.</span>
            </p>
          </section>

          <section>
            <SectionTitle index="3">Keyboard</SectionTitle>
            <ul className="grid grid-cols-1 gap-px overflow-hidden rounded border border-line bg-line sm:grid-cols-2">
              {SHORTCUTS.map(([keys, label]) => (
                <li
                  key={keys}
                  // An odd last item spans both columns so the grid never shows an empty cell.
                  className="flex items-center justify-between gap-3 bg-panel px-3 py-1.5 text-[12px] sm:last:odd:col-span-2"
                >
                  <span className="text-zinc-400">{label}</span>
                  <kbd className="num shrink-0 rounded-sm border border-line bg-canvas px-1.5 py-px text-[11px] text-zinc-300">
                    {keys}
                  </kbd>
                </li>
              ))}
            </ul>
            <p className="mt-1.5 text-[10.5px] text-zinc-600">
              Row and page keys work in the Audit Workstation once a case has finished processing.
            </p>
          </section>
        </div>
      </div>
    </div>
  );
}
