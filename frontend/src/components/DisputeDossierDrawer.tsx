"use client";

import { Check, Copy, Download, FileWarning, LoaderCircle, RotateCcw, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError, getDisputeLetter } from "@/lib/api";
import { formatMoney, isPositive, shortId } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { AuditReportResponse, DisputeLetterResponse } from "@/types/forensics";

interface DisputeDossierDrawerProps {
  report: AuditReportResponse;
  onClose: () => void;
  /** Offer the optional prose polish (only when the backend runs with an Anthropic key). */
  polishAvailable: boolean;
}

const COPIED_MS = 1800;

interface SheetBlock {
  table: boolean;
  text: string;
}

/** Group the notice into pipe-table blocks (kept unwrapped, aligned) and prose blocks (wrapped). */
function sheetBlocks(markdown: string): SheetBlock[] {
  const blocks: SheetBlock[] = [];
  for (const line of markdown.split("\n")) {
    const table = line.trimStart().startsWith("|");
    const last = blocks.at(-1);
    if (last && last.table === table) last.text += `\n${line}`;
    else blocks.push({ table, text: line });
  }
  return blocks;
}

function noticeFilename(report: AuditReportResponse): string {
  const base = (report.invoice_number ?? shortId(report.job_id))
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return `dispute-notice-${base || shortId(report.job_id)}.md`;
}

/**
 * Slide-over with the billing-dispute notice built by `app/services/dispute_generator.py`.
 * Every figure in the letter comes from the audit report; this panel only displays it.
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
        setError(cause instanceof ApiError ? cause.message : "Could not build the dispute notice.");
        setLoading(false);
      });
    return () => controller.abort();
  }, [jobId, polish, reloadToken]);

  useEffect(() => {
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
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
      setError("Clipboard access was blocked by the browser. Use Download instead.");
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

  const disputed = letter?.total_disputed ?? report.total_overcharge;

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div className="overlay-in absolute inset-0 bg-black/60" onMouseDown={onClose} aria-hidden="true" />
      <aside
        role="dialog"
        aria-modal="true"
        aria-labelledby="dossier-title"
        className="slide-in-right inset-hairline relative flex h-full w-full max-w-[920px] flex-col border-l border-line bg-surface shadow-[-16px_0_48px_rgba(0,0,0,0.55)]"
      >
        <header className="flex h-12 shrink-0 items-center gap-3 border-b border-line px-4">
          <FileWarning size={15} className="shrink-0 text-critical" />
          <div className="min-w-0 flex-1">
            <h2 id="dossier-title" className="text-[11px] font-medium tracking-[0.12em] text-zinc-400 uppercase">
              Dispute Dossier
            </h2>
            <p className="truncate text-[12px] text-zinc-200" title={letter?.subject}>
              {letter?.subject ?? report.vendor_name ?? report.filename}
            </p>
          </div>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            className="rounded p-1.5 text-zinc-500 hover:bg-hover hover:text-zinc-200"
            aria-label="Close dispute dossier"
          >
            <X size={15} />
          </button>
        </header>

        {/* Figures */}
        <dl className="grid shrink-0 grid-cols-3 gap-px border-b border-line bg-line">
          {(
            [
              ["Billed", formatMoney(report.total_billed, report.currency), "text-zinc-100"],
              ["Verified fair", formatMoney(report.total_verified_fair, report.currency), "text-verified"],
              [
                "Amount disputed",
                formatMoney(disputed, report.currency),
                isPositive(disputed) ? "text-critical font-medium" : "text-zinc-300",
              ],
            ] as const
          ).map(([term, value, tone]) => (
            <div key={term} className="bg-surface px-4 py-2.5">
              <dt className="text-[10.5px] tracking-[0.12em] text-zinc-500 uppercase">{term}</dt>
              <dd className={cn("num truncate text-[16px] leading-tight", tone)}>{value}</dd>
            </div>
          ))}
        </dl>

        {/* Toolbar */}
        <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-line px-4 py-2">
          <button
            type="button"
            onClick={() => void copy()}
            disabled={!letter || loading}
            className={cn(
              "flex h-7 items-center gap-1.5 rounded border px-2.5 text-[12px] disabled:cursor-not-allowed disabled:opacity-50",
              copied
                ? "border-verified/50 bg-verified/10 text-verified"
                : "border-line text-zinc-300 hover:bg-hover hover:text-zinc-100",
            )}
          >
            {copied ? <Check size={13} /> : <Copy size={13} />}
            {copied ? "Copied" : "Copy to Clipboard"}
          </button>
          <button
            type="button"
            onClick={download}
            disabled={!letter || loading}
            className="flex h-7 items-center gap-1.5 rounded bg-zinc-100 px-2.5 text-[12px] font-medium text-zinc-950 hover:bg-white disabled:cursor-not-allowed disabled:bg-zinc-800 disabled:text-zinc-500"
          >
            <Download size={13} />
            Download .md Notice
          </button>
          <span className="flex-1" />
          {polishAvailable && (
            <label
              className="flex h-7 cursor-pointer items-center gap-2 rounded border border-line px-2.5 text-[12px] text-zinc-400 select-none hover:bg-hover"
              title="Claude may rewrite the summary paragraph only. Any rewrite that changes a number is rejected."
            >
              <input
                type="checkbox"
                checked={polish}
                onChange={(event) => setPolish(event.target.checked)}
                className="size-3.5 accent-zinc-200"
              />
              Polish summary prose
            </label>
          )}
          {letter && (
            <span className="num text-[10.5px] tracking-wide text-zinc-600 uppercase">
              summary: {letter.summary_source}
            </span>
          )}
        </div>

        {/* Document sheet */}
        <div className="min-h-0 flex-1 overflow-auto bg-well p-4">
          {loading && !letter ? (
            <div className="flex h-full items-center justify-center gap-2 text-[12px] text-zinc-500">
              <LoaderCircle size={14} className="animate-spin" /> Building notice from audit findings…
            </div>
          ) : error && !letter ? (
            <div className="mx-auto max-w-md rounded-md border border-line bg-panel p-4">
              <div className="mb-1 text-[11px] font-medium tracking-[0.12em] text-warning">NOTICE UNAVAILABLE</div>
              <p className="text-[12px] text-zinc-300">{error}</p>
              <button
                type="button"
                onClick={() => setReloadToken((token) => token + 1)}
                className="mt-3 flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12px] text-zinc-300 hover:bg-hover"
              >
                <RotateCcw size={13} /> Retry
              </button>
            </div>
          ) : letter ? (
            <article
              className={cn(
                "inset-hairline mx-auto max-w-[860px] rounded-md border border-line bg-panel px-6 py-5 transition-opacity",
                loading && "opacity-60",
              )}
            >
              {error && (
                <div role="alert" className="mb-3 rounded border border-warning/40 bg-warning/10 px-2.5 py-2 text-[12px] text-warning">
                  {error}
                </div>
              )}
              {sheetBlocks(letter.letter_markdown).map((block, index) => (
                <pre
                  key={index}
                  className={cn(
                    "num font-mono leading-[1.65]",
                    block.table
                      ? "my-3 overflow-x-auto text-[10.5px] whitespace-pre text-zinc-200"
                      : "text-[11.5px] whitespace-pre-wrap text-zinc-300",
                  )}
                >
                  {block.text}
                </pre>
              ))}
            </article>
          ) : null}
        </div>

        {letter && letter.citations.length > 0 && (
          <footer className="shrink-0 border-t border-line px-4 py-2.5">
            <div className="mb-1 text-[10.5px] tracking-[0.12em] text-zinc-500 uppercase">Regulatory sources cited</div>
            <ul className="flex flex-wrap gap-1.5">
              {letter.citations.map((citation) => (
                <li
                  key={citation}
                  className="num max-w-full truncate rounded-sm border border-line bg-well px-1.5 py-0.5 text-[10.5px] text-zinc-400"
                  title={citation}
                >
                  {citation}
                </li>
              ))}
            </ul>
          </footer>
        )}
      </aside>
    </div>
  );
}
