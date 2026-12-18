"use client";

import { FileText, Home, LoaderCircle, RefreshCw, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";

import { displayName, formatMoney, formatMoneyWhole, formatRelativeTime, isPositive } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { JobSummary } from "@/types/forensics";

interface CaseSidebarProps {
  jobs: JobSummary[];
  loading: boolean;
  error: string | null;
  activeJobId: string | null;
  isHomeActive: boolean;
  open: boolean;
  onHome: () => void;
  onSelect: (jobId: string) => void;
  onDelete: (jobId: string) => Promise<void>;
  onRefresh: () => void;
}

/** Concise outcome: a dot and a few words, coloured by audit status. */
function statusOf(job: JobSummary): { text: string; tone: string; dot: string; mono?: boolean } {
  if (job.status === "COMPLETED") {
    return isPositive(job.total_overcharge)
      ? { text: `${formatMoneyWhole(job.total_overcharge, job.currency)} over`, tone: "text-critical", dot: "bg-critical", mono: true }
      : { text: "Fair", tone: "text-verified", dot: "bg-verified" };
  }
  if (job.status === "FAILED") return { text: "Failed", tone: "text-critical", dot: "bg-critical" };
  return { text: job.status === "QUEUED" ? "Queued" : "Running", tone: "text-warning", dot: "bg-warning" };
}

function SkeletonRow() {
  return (
    <li className="flex flex-col gap-2 border-b border-white/[0.04] px-3 py-3" aria-hidden="true">
      <span className="flex justify-between gap-6">
        <span className="h-2.5 flex-1 rounded-sm bg-white/[0.06]" />
        <span className="h-2.5 w-14 rounded-sm bg-white/[0.06]" />
      </span>
      <span className="flex justify-between">
        <span className="h-2 w-10 rounded-sm bg-white/[0.04]" />
        <span className="h-2 w-16 rounded-sm bg-white/[0.04]" />
      </span>
    </li>
  );
}

export function CaseSidebar({
  jobs,
  loading,
  error,
  activeJobId,
  isHomeActive,
  open,
  onHome,
  onSelect,
  onDelete,
  onRefresh,
}: CaseSidebarProps) {
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());

  // Keep relative timestamps fresh without re-fetching.
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);

  const confirmDelete = async (jobId: string) => {
    setConfirmId(null);
    setDeletingId(jobId);
    try {
      await onDelete(jobId);
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <aside
      className={cn(
        "flex h-full w-[248px] shrink-0 flex-col border-r border-line-subtle bg-chrome",
        "max-lg:absolute max-lg:inset-y-0 max-lg:left-0 max-lg:z-40 max-lg:shadow-[12px_0_32px_rgba(0,0,0,0.5)]",
        !open && "hidden",
      )}
      aria-label="History"
    >
      <div className="relative shrink-0 border-b border-white/[0.06] p-1.5">
        {isHomeActive && (
          <span className="absolute inset-y-0 left-0 w-0.5 bg-fg" aria-hidden="true" />
        )}
        <button
          type="button"
          onClick={onHome}
          aria-current={isHomeActive ? "page" : undefined}
          className={cn(
            "flex h-8 w-full items-center gap-2 rounded px-1.5 text-[12.5px] font-medium transition-colors",
            isHomeActive ? "bg-hover text-fg" : "text-fg-2 hover:bg-hover hover:text-fg",
          )}
        >
          <Home size={14} className={cn("shrink-0", isHomeActive ? "text-fg" : "text-fg-3")} />
          <span>Home</span>
        </button>
      </div>

      <div className="flex h-10 shrink-0 items-center justify-between border-b border-white/[0.06] px-3">
        <span className="flex items-baseline gap-2">
          <span className="text-[12px] font-medium text-fg-2">History</span>
          <span className="num text-[11px] text-fg-3">{jobs.length}</span>
        </span>
        <button
          type="button"
          onClick={onRefresh}
          className="flex size-6 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg"
          aria-label="Refresh history"
          title="Refresh"
        >
          <RefreshCw size={12} className={cn(loading && "animate-spin")} />
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {error && (
          <div className="m-3 rounded-md border border-critical-line bg-critical-soft px-2.5 py-2 text-[12px] leading-snug text-fg">
            {error}
          </div>
        )}

        {loading && jobs.length === 0 && !error && (
          <ul aria-label="Loading history">
            <SkeletonRow />
            <SkeletonRow />
            <SkeletonRow />
          </ul>
        )}

        {!loading && !error && jobs.length === 0 && (
          <div className="flex flex-col items-center gap-1.5 px-6 py-16 text-center">
            <FileText size={20} className="mb-1 text-fg-4" strokeWidth={1.5} />
            <span className="text-[12px] text-fg-2">No audits yet</span>
            <span className="text-[11px] text-fg-3">Uploaded bills appear here.</span>
          </div>
        )}

        {jobs.length > 0 && (
          <ul>
            {jobs.map((job) => {
              const active = job.job_id === activeJobId;
              const confirming = confirmId === job.job_id;
              const deleting = deletingId === job.job_id;
              const name = job.vendor_name ? displayName(job.vendor_name) : job.filename;
              const status = statusOf(job);
              return (
                <li
                  key={job.job_id}
                  className={cn(
                    "group relative border-b border-white/[0.04] transition-colors",
                    active ? "bg-hover" : "hover:bg-hover",
                  )}
                >
                  {active && <span className="absolute inset-y-0 left-0 w-0.5 bg-fg" aria-hidden="true" />}
                  {/* The whole row selects the audit; the row's own controls sit above it. */}
                  <button
                    type="button"
                    onClick={() => onSelect(job.job_id)}
                    className="absolute inset-0 focus-visible:outline-offset-[-2px]"
                    aria-current={active ? "true" : undefined}
                    aria-label={`Open audit: ${name}`}
                    title={`${name} · ${job.filename}`}
                  />
                  <div className="pointer-events-none relative flex flex-col gap-1 px-3 py-2.5">
                    <span className="flex items-baseline justify-between gap-3">
                      <span className="min-w-0 truncate text-[12.5px] font-medium text-fg">{name}</span>
                      <span className="num shrink-0 text-[12px] text-[#D4D4D8]">
                        {job.status === "COMPLETED" ? formatMoney(job.total_billed, job.currency) : "—"}
                      </span>
                    </span>
                    <span className="flex h-5 items-center justify-between gap-2 text-[11px]">
                      {confirming ? (
                        <span className="pointer-events-auto flex w-full items-center justify-between gap-2">
                          <span className="text-fg-2">Delete?</span>
                          <span className="flex items-center gap-1">
                            <button
                              type="button"
                              onClick={() => void confirmDelete(job.job_id)}
                              className="h-5 rounded px-1.5 font-medium text-critical transition-colors hover:bg-critical-soft"
                            >
                              Confirm
                            </button>
                            <button
                              type="button"
                              onClick={() => setConfirmId(null)}
                              className="h-5 rounded px-1.5 text-fg-2 transition-colors hover:bg-selected hover:text-fg"
                            >
                              Cancel
                            </button>
                          </span>
                        </span>
                      ) : (
                        <>
                          <span className="text-fg-3">{formatRelativeTime(job.created_at, now)}</span>
                          <span className="flex min-w-0 items-center gap-2">
                            <button
                              type="button"
                              onClick={() => setConfirmId(job.job_id)}
                              disabled={deleting}
                              className={cn(
                                "pointer-events-auto flex size-5 items-center justify-center rounded text-fg-3 opacity-0 transition-opacity hover:bg-selected hover:text-critical focus-visible:opacity-100 group-focus-within:opacity-100 group-hover:opacity-100",
                                deleting && "opacity-100",
                              )}
                              aria-label={`Delete ${name}`}
                              title="Delete audit"
                            >
                              {deleting ? <LoaderCircle size={11} className="animate-spin" /> : <Trash2 size={11} />}
                            </button>
                            <span className={cn("flex items-center gap-1.5 whitespace-nowrap", status.tone)}>
                              <span className={cn("size-1.5 shrink-0 rounded-full", status.dot)} />
                              <span className={cn(status.mono && "num")}>{status.text}</span>
                            </span>
                          </span>
                        </>
                      )}
                    </span>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <div className="flex shrink-0 items-center justify-between border-t border-white/[0.06] px-3 py-2.5 text-[11px] text-fg-3">
        {(
          [
            ["bg-critical", "Overcharge"],
            ["bg-warning", "Warning"],
            ["bg-verified", "Fair"],
          ] as const
        ).map(([dot, label]) => (
          <span key={label} className="flex items-center gap-1.5">
            <span className={cn("size-1.5 shrink-0 rounded-full", dot)} />
            {label}
          </span>
        ))}
      </div>
    </aside>
  );
}
