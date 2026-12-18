"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";

import { cn, isEditableTarget } from "@/lib/utils";

interface HowItWorksModalProps {
  onClose: () => void;
}

type Tab = "overview" | "shortcuts" | "architecture";

const TABS: ReadonlyArray<readonly [Tab, string]> = [
  ["overview", "Overview"],
  ["shortcuts", "Shortcuts"],
  ["architecture", "Architecture"],
];

const PIPELINE: ReadonlyArray<readonly [string, string]> = [
  ["Reading document", "The bill’s text is read, and every line keeps its position on the page."],
  ["Extracting line items", "Each charge becomes a line with its quantity, rate, tax and total."],
  ["Matching rate schedules", "Every line is matched to an official NPPA, CGHS or OEM rate-schedule item."],
  ["Auditing charges", "Seven fixed checks compare each charge with its schedule and with the bill’s own math."],
];

const CHECKS: ReadonlyArray<{ name: string; severity: "critical" | "warning"; what: string }> = [
  { name: "Above ceiling price", severity: "critical", what: "A unit price higher than the scheduled maximum, scaled to the billed pack size." },
  { name: "Duplicate charge", severity: "critical", what: "The same service or item billed more than once." },
  { name: "Billed days exceed stay", severity: "critical", what: "More room or ICU days billed than the admission lasted." },
  { name: "Line arithmetic error", severity: "critical", what: "A line total larger than quantity × rate plus tax." },
  { name: "Grand total mismatch", severity: "critical", what: "A grand total higher than the sum of the lines." },
  { name: "Wrong GST slab", severity: "warning", what: "A GST rate different from the item’s statutory rate, such as 18% on an exempt test." },
  { name: "Unbundled consumable", severity: "warning", what: "Routine supplies (gloves, syringes, gauze) charged on top of room or procedure fees." },
];

const SHORTCUTS: ReadonlyArray<readonly [string[], string]> = [
  [["Ctrl / ⌘", "K"], "Search audits, samples and actions"],
  [["↑", "↓"], "Previous / next ledger line"],
  [["[", "]"], "Previous / next document page"],
  [["/"], "Search the ledger"],
  [["U"], "New audit"],
  [["?"], "Open this guide"],
  [["Esc"], "Clear selection or close a dialog"],
];

const ARCHITECTURE: ReadonlyArray<readonly [string, string]> = [
  [
    "Extraction",
    "Digital PDFs are read from their text layer with PyMuPDF; scans and photos are deskewed and read by RapidOCR. Each line keeps a normalised bounding box. When an Anthropic key is configured, Claude only structures the text into line items; otherwise a structured row parser does.",
  ],
  [
    "Matching",
    "Tier 1 resolves exact SKUs and aliases. Tier 2 ranks the catalogue twice — pg_trgm trigram similarity and pgvector embeddings (384 dimensions) — and fuses the two rankings with reciprocal-rank fusion. Below the confidence floor the matcher abstains.",
  ],
  [
    "Rule engine",
    "Seven deterministic Python rules, zero LLM involvement, with fixed-point Decimal arithmetic (ROUND_HALF_UP to 0.01). Every finding is reproducible from database state alone, and fair value + overcharge always equals the billed total.",
  ],
  [
    "Runtime",
    "FastAPI accepts the upload and returns a job id immediately; an ARQ worker on Redis runs the pipeline; progress streams to the browser over Server-Sent Events with a polling fallback. Identical files are recognised by SHA-256 and reuse their saved audit unless the cache is skipped.",
  ],
];

function Keycap({ children }: { children: ReactNode }) {
  return (
    <kbd className="num inline-flex h-5 min-w-5 items-center justify-center rounded border border-line bg-recessed px-1.5 text-[11px] text-fg-2">
      {children}
    </kbd>
  );
}

/**
 * Plain-English guide: how an audit runs and the seven checks, keyboard shortcuts, and (only
 * here) the technical architecture. Esc or ? closes it; Tab focus is trapped while open.
 */
export function HowItWorksModal({ onClose }: HowItWorksModalProps) {
  const [tab, setTab] = useState<Tab>("overview");
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape" || (event.key === "?" && !isEditableTarget(event.target))) {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, [onClose]);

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
      className="fade-in fixed inset-0 z-[60] flex items-start justify-center bg-black/60 p-4 pt-[8vh]"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="how-it-works-title"
        onKeyDown={trapFocus}
        className="dialog-in flex max-h-[84vh] w-full max-w-[600px] flex-col overflow-hidden rounded-lg border border-white/[0.12] bg-surface shadow-2xl"
      >
        <div className="flex shrink-0 items-center justify-between px-4 pt-3.5">
          <h2 id="how-it-works-title" className="text-[13px] font-medium text-fg">
            How it works
          </h2>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            className="flex size-7 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg"
            aria-label="Close (Esc)"
            title="Close (Esc)"
          >
            <X size={14} />
          </button>
        </div>

        <div className="flex shrink-0 gap-5 border-b border-line-subtle px-4" role="tablist" aria-label="Guide sections">
          {TABS.map(([key, label]) => {
            const active = tab === key;
            return (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setTab(key)}
                className={cn("relative h-9 text-[13px] transition-colors", active ? "text-fg" : "text-fg-2 hover:text-fg")}
              >
                {label}
                {active && <span className="absolute inset-x-0 -bottom-px h-0.5 rounded-full bg-fg" />}
              </button>
            );
          })}
        </div>

        <div className="min-h-0 overflow-y-auto p-4" role="tabpanel" tabIndex={0} aria-label={tab}>
          {tab === "overview" && (
            <div className="flex flex-col gap-5">
              <section>
                <h3 className="mb-2 text-[12px] font-medium text-fg-2">How an audit runs</h3>
                <ol className="flex flex-col divide-y divide-white/[0.06] rounded-md border border-line-subtle">
                  {PIPELINE.map(([title, detail], index) => (
                    <li key={title} className="flex gap-3 px-3 py-2.5">
                      <span className="num w-4 shrink-0 text-[12px] text-fg-3">{index + 1}</span>
                      <span>
                        <span className="block text-[13px] text-fg">{title}</span>
                        <span className="block text-[12px] leading-snug text-fg-2">{detail}</span>
                      </span>
                    </li>
                  ))}
                </ol>
              </section>
              <section>
                <h3 className="mb-2 text-[12px] font-medium text-fg-2">The seven billing checks</h3>
                <ul className="flex flex-col divide-y divide-white/[0.06] rounded-md border border-line-subtle">
                  {CHECKS.map(({ name, severity, what }) => (
                    <li key={name} className="flex gap-3 px-3 py-2.5">
                      <span
                        className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", severity === "critical" ? "bg-critical" : "bg-warning")}
                        aria-label={severity === "critical" ? "Critical" : "Warning"}
                      />
                      <span>
                        <span className="block text-[13px] text-fg">{name}</span>
                        <span className="block text-[12px] leading-snug text-fg-2">{what}</span>
                      </span>
                    </li>
                  ))}
                </ul>
                <p className="mt-2 text-[11px] text-fg-3">
                  Every amount above the fair value counts toward the overcharge, and every finding cites the schedule it
                  relies on.
                </p>
              </section>
            </div>
          )}

          {tab === "shortcuts" && (
            <div>
              <table className="w-full border-collapse text-[13px]">
                <tbody>
                  {SHORTCUTS.map(([keys, label]) => (
                    <tr key={label} className="border-b border-white/[0.06] last:border-b-0">
                      <td className="py-2 pr-4 text-fg-2">{label}</td>
                      <td className="py-2 text-right whitespace-nowrap">
                        <span className="inline-flex items-center gap-1">
                          {keys.map((key) => (
                            <Keycap key={key}>{key}</Keycap>
                          ))}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="mt-3 text-[11px] text-fg-3">Line and page keys work once an audit has finished.</p>
            </div>
          )}

          {tab === "architecture" && (
            <dl className="flex flex-col gap-4">
              {ARCHITECTURE.map(([term, detail]) => (
                <div key={term}>
                  <dt className="text-[12px] font-medium text-fg">{term}</dt>
                  <dd className="mt-1 text-[12px] leading-relaxed text-fg-2">{detail}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
      </div>
    </div>
  );
}
