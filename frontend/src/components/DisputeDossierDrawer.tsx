"use client";

import { Check, Copy, Download, Printer, RotateCcw, X } from "lucide-react";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { ApiError, getDisputeLetter } from "@/lib/api";
import { displayName, formatMoney, isPositive, shortId } from "@/lib/format";
import { parseNotice, type Inline, type NoticeBlock } from "@/lib/markdown";
import { cn } from "@/lib/utils";
import type { AuditReportResponse, DisputeLetterResponse } from "@/types/forensics";

interface DisputeDossierDrawerProps {
  report: AuditReportResponse;
  onClose: () => void;
  /** Offer the optional prose polish (only when the backend runs with an Anthropic key). */
  polishAvailable: boolean;
}

const COPIED_MS = 2000;

function noticeFilename(report: AuditReportResponse): string {
  const base = (report.invoice_number ?? shortId(report.job_id))
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return `dispute-notice-${base || shortId(report.job_id)}.md`;
}

/** Inline runs; amounts inside the text keep tabular figures via the parent's font settings. */
function Runs({ runs }: { runs: Inline[] }) {
  return (
    <>
      {runs.map((run, index) =>
        run.bold ? <strong key={index}>{run.text}</strong> : <Fragment key={index}>{run.text}</Fragment>,
      )}
    </>
  );
}

/**
 * The notice as a document. `variant="screen"` is the dark editorial sheet; `variant="print"`
 * is unstyled semantic HTML that the print stylesheet sets in black ink on white paper.
 */
function NoticeDocument({ blocks, variant }: { blocks: NoticeBlock[]; variant: "screen" | "print" }) {
  const screen = variant === "screen";
  return (
    <>
      {blocks.map((block, index) => {
        switch (block.kind) {
          case "heading": {
            const content = <Runs runs={block.inline} />;
            if (block.level <= 1) {
              return (
                <h1 key={index} className={cn(screen && "mb-4 text-[18px] font-medium tracking-[-0.02em] text-fg")}>
                  {content}
                </h1>
              );
            }
            return (
              <h2 key={index} className={cn(screen && "mt-7 mb-2 text-[13px] font-medium text-fg")}>
                {content}
              </h2>
            );
          }
          case "paragraph":
            return (
              <p key={index} className={cn(screen && "mb-3 text-[13px] leading-relaxed text-[#D4D4D8] [&_strong]:font-medium [&_strong]:text-fg")}>
                {block.lines.map((line, lineIndex) => (
                  <Fragment key={lineIndex}>
                    {lineIndex > 0 && <br />}
                    <Runs runs={line} />
                  </Fragment>
                ))}
              </p>
            );
          case "list": {
            const items = block.items.map((item, itemIndex) => (
              <li key={itemIndex} className={cn(screen && "pl-1")}>
                <Runs runs={item} />
              </li>
            ));
            const listClass = cn(screen && "mb-3 flex flex-col gap-1 pl-5 text-[13px] leading-relaxed text-[#D4D4D8] marker:text-fg-3");
            return block.ordered ? (
              <ol key={index} className={cn(listClass, screen && "list-decimal")}>
                {items}
              </ol>
            ) : (
              <ul key={index} className={cn(listClass, screen && "list-disc")}>
                {items}
              </ul>
            );
          }
          case "table": {
            const cellClass = (column: number, head: boolean): string =>
              cn(
                screen && "border-b border-white/[0.06] px-2.5 py-1.5 align-top",
                screen && (head ? "text-[11px] font-medium text-fg-2" : "text-[12px] text-fg"),
                screen && (block.align[column] === "right" ? "num text-right whitespace-nowrap" : "text-left"),
              );
            const headerEmpty = block.header.every((cell) => cell.every((run) => run.text.trim() === ""));
            return (
              <div key={index} className={cn(screen && "mb-4 overflow-x-auto rounded-md border border-white/[0.08]")}>
                <table className={cn(screen && "w-full border-collapse [&_strong]:font-medium")}>
                  {!headerEmpty && (
                    <thead className={cn(screen && "bg-white/[0.02]")}>
                      <tr>
                        {block.header.map((cell, column) => (
                          <th key={column} data-align={block.align[column]} className={cellClass(column, true)}>
                            <Runs runs={cell} />
                          </th>
                        ))}
                      </tr>
                    </thead>
                  )}
                  <tbody>
                    {block.rows.map((row, rowIndex) => (
                      <tr key={rowIndex} className={cn(screen && "last:[&>td]:border-b-0")}>
                        {row.map((cell, column) => (
                          <td key={column} data-align={block.align[column]} className={cellClass(column, false)}>
                            <Runs runs={cell} />
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );
          }
        }
        return null;
      })}
    </>
  );
}

function ToolbarButton({
  onClick,
  disabled,
  children,
  primary,
  title,
}: {
  onClick: () => void;
  disabled?: boolean;
  children: ReactNode;
  primary?: boolean;
  title?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={cn(
        "flex h-7 items-center gap-1.5 rounded px-2.5 text-[12px] transition-colors disabled:cursor-not-allowed disabled:opacity-50",
        primary
          ? "bg-cta font-medium text-cta-fg hover:bg-cta-hover"
          : "border border-line text-fg hover:border-line-strong hover:bg-hover",
      )}
    >
      {children}
    </button>
  );
}

/**
 * Slide-over with the billing dispute notice built by `app/services/dispute_generator.py`.
 * Every figure comes from the audit report; this panel only formats and exports it.
 */
export function DisputeDossierDrawer({ report, onClose, polishAvailable }: DisputeDossierDrawerProps) {
  const [letter, setLetter] = useState<DisputeLetterResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [polish, setPolish] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);
  const [copied, setCopied] = useState(false);
  const closeRef = useRef<HTMLButtonElement>(null);
  const jobId = report.job_id;

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    getDisputeLetter(jobId, { polish }, controller.signal)
      .then((result) => {
        setLetter(result);
        setLoading(false);
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === "AbortError") return;
        setError(cause instanceof ApiError ? cause.message : "Could not prepare the dispute notice.");
        setLoading(false);
      });
    return () => controller.abort();
  }, [jobId, polish, reloadToken]);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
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

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), COPIED_MS);
    return () => clearTimeout(timer);
  }, [copied]);

  const copy = useCallback(async () => {
    if (!letter) return;
    try {
      await navigator.clipboard.writeText(letter.letter_markdown);
      setCopied(true);
    } catch {
      setError("The browser blocked clipboard access. Use Download instead.");
    }
  }, [letter]);

  const download = useCallback(() => {
    if (!letter) return;
    const blob = new Blob([letter.letter_markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = noticeFilename(report);
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }, [letter, report]);

  const print = useCallback(() => {
    if (letter) window.print();
  }, [letter]);

  // The print document lives directly under <body> so the print stylesheet can hide the app.
  const [printHost, setPrintHost] = useState<HTMLElement | null>(null);
  useEffect(() => setPrintHost(document.body), []);

  const blocks = useMemo(() => (letter ? parseNotice(letter.letter_markdown) : []), [letter]);
  const disputed = letter?.total_disputed ?? report.total_overcharge;
  const vendor = report.vendor_name ? displayName(report.vendor_name) : report.filename;

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div className="fade-in absolute inset-0 bg-black/60" onMouseDown={onClose} aria-hidden="true" />
      <aside
        role="dialog"
        aria-modal="true"
        aria-labelledby="dossier-title"
        className="sheet-in relative flex h-full w-full max-w-[680px] flex-col border-l border-white/[0.1] bg-surface shadow-[-16px_0_48px_rgba(0,0,0,0.5)]"
      >
        <header className="flex shrink-0 flex-wrap items-center gap-2 border-b border-line-subtle px-4 py-2.5">
          <h2 id="dossier-title" className="mr-auto text-[13px] font-medium text-fg">
            Dispute Notice
          </h2>
          <ToolbarButton onClick={() => void copy()} disabled={!letter || loading}>
            {copied ? <Check size={13} className="text-verified" /> : <Copy size={13} />}
            {copied ? "Copied" : "Copy Text"}
          </ToolbarButton>
          <ToolbarButton onClick={download} disabled={!letter || loading}>
            <Download size={13} />
            Download .md
          </ToolbarButton>
          <ToolbarButton
            onClick={print}
            disabled={!letter || loading}
            primary
            title="Opens the print dialog with only the notice; choose “Save as PDF” for a PDF"
          >
            <Printer size={13} />
            Print / Save PDF
          </ToolbarButton>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            className="ml-1 flex size-7 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg"
            aria-label="Close dispute notice (Esc)"
            title="Close (Esc)"
          >
            <X size={15} />
          </button>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto">
          {/* Summary */}
          <div className="border-b border-line-subtle px-5 py-4">
            <p className="text-[12px] text-fg-3">
              To <span className="text-fg-2">{vendor}</span>
              {report.invoice_number && (
                <>
                  {" "}
                  · Invoice <span className="num text-fg-2">{report.invoice_number}</span>
                </>
              )}
            </p>
            <p className="mt-1 text-[13px] leading-snug text-fg">{letter?.subject ?? "Preparing notice…"}</p>
            <dl className="mt-3 flex flex-wrap gap-x-8 gap-y-2">
              <div>
                <dt className="text-[11px] text-fg-3">Amount disputed</dt>
                <dd className={cn("num text-[18px] font-medium", isPositive(disputed) ? "text-critical" : "text-fg")}>
                  {formatMoney(disputed, report.currency)}
                </dd>
              </div>
              <div>
                <dt className="text-[11px] text-fg-3">Billed</dt>
                <dd className="num text-[18px] font-medium text-fg">{formatMoney(report.total_billed, report.currency)}</dd>
              </div>
              <div>
                <dt className="text-[11px] text-fg-3">Verified fair</dt>
                <dd className="num text-[18px] font-medium text-fg">
                  {formatMoney(report.total_verified_fair, report.currency)}
                </dd>
              </div>
            </dl>
            {polishAvailable && (
              <label
                className="mt-3 flex w-fit cursor-pointer items-center gap-2 text-[12px] text-fg-2 select-none hover:text-fg"
                title="Claude may reword the summary paragraph only. Any rewrite that changes a number is rejected."
              >
                <input
                  type="checkbox"
                  checked={polish}
                  onChange={(event) => setPolish(event.target.checked)}
                  className="size-3.5 accent-[#EDEDEF]"
                />
                Polish summary wording
              </label>
            )}
          </div>

          {/* Document */}
          <div className="p-5">
            {loading && !letter ? (
              <div className="flex flex-col gap-3 rounded-lg border border-white/[0.06] bg-[#0E0E11] p-6" aria-label="Loading notice">
                <span className="h-3.5 w-2/3 rounded-sm bg-white/[0.06]" />
                <span className="h-2.5 w-full rounded-sm bg-white/[0.04]" />
                <span className="h-2.5 w-5/6 rounded-sm bg-white/[0.04]" />
                <span className="mt-4 h-2.5 w-full rounded-sm bg-white/[0.04]" />
                <span className="h-2.5 w-4/5 rounded-sm bg-white/[0.04]" />
              </div>
            ) : error && !letter ? (
              <div className="rounded-md border border-critical-line bg-critical-soft p-4">
                <div className="text-[12px] font-medium text-critical">Notice unavailable</div>
                <p className="mt-1 text-[12px] text-fg">{error}</p>
                <button
                  type="button"
                  onClick={() => setReloadToken((token) => token + 1)}
                  className="mt-3 flex h-7 items-center gap-1.5 rounded border border-line px-2.5 text-[12px] text-fg transition-colors hover:border-line-strong hover:bg-hover"
                >
                  <RotateCcw size={12} /> Retry
                </button>
              </div>
            ) : letter ? (
              <article
                className={cn(
                  "rounded-lg border border-white/[0.06] bg-[#0E0E11] px-6 py-6 transition-opacity",
                  loading && "opacity-60",
                )}
              >
                {error && (
                  <div role="alert" className="mb-4 rounded-md border border-critical-line bg-critical-soft px-3 py-2 text-[12px] text-fg">
                    {error}
                  </div>
                )}
                <NoticeDocument blocks={blocks} variant="screen" />
                {letter.citations.length > 0 && (
                  <div className="mt-6 border-t border-white/[0.06] pt-3">
                    <div className="mb-1.5 text-[11px] font-medium text-fg-2">Sources cited</div>
                    <ul className="flex flex-col gap-1 text-[11.5px] leading-snug text-fg-3">
                      {letter.citations.map((citation) => (
                        <li key={citation} className="break-words">
                          {citation}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </article>
            ) : null}
          </div>
        </div>
      </aside>

      {printHost &&
        letter &&
        createPortal(
          <div className="print-root" aria-hidden="true">
            <NoticeDocument blocks={blocks} variant="print" />
            {letter.citations.length > 0 && (
              <div className="print-citations">Sources cited: {letter.citations.join(" · ")}</div>
            )}
          </div>,
          printHost,
        )}
    </div>
  );
}
