"use client";

import { FileText, RefreshCw, Trash } from "lucide-react";
import { useEffect, useState } from "react";

import { formatMoney, formatRelativeTime, isPositive } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { JobSummary } from "@/types/forensics";

interface CaseSidebarProps {
  jobs: JobSummary[];
  loading: boolean;
  error: string | null;
  activeJobId: string | null;
  open: boolean;
  onSelect: (jobId: string) => void;
  onDelete: (jobId: string) => Promise<void>;
  onRefresh: () => void;
}

/** Status dot: colour only carries audit outcome (crimson overcharge, emerald fair). */
function caseDot(job: JobSummary): string {
  if (job.status === "QUEUED" || job.status === "PROCESSING") return "bg-zinc-400 animate-pulse";
  if (job.status === "FAILED") return "bg-warning";
  return isPositive(job.total_overcharge) ? "bg-critical" : "bg-verified";
}

function statusLabel(job: JobSummary): string {
  if (job.status === "COMPLETED") return isPositive(job.total_overcharge) ? "Overcharged" : "Fair";
  if (job.status === "FAILED") return "Failed";
  if (job.status === "QUEUED") return "Queued";
  return "Processing";
}

export function CaseSidebar({
  jobs,
  loading,
  error,
  activeJobId,
  open,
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

  useEffect(() => {
    if (!confirmId) return;
    const timer = setTimeout(() => setConfirmId(null), 3000);
    return () => clearTimeout(timer);
  }, [confirmId]);

  const handleDelete = async (jobId: string) => {
    if (confirmId !== jobId) {
      setConfirmId(jobId);
      return;
    }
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
        "flex h-full w-[260px] shrink-0 flex-col border-r border-line bg-panel",
        "max-lg:absolute max-lg:inset-y-0 max-lg:left-0 max-lg:z-40 max-lg:shadow-[8px_0_24px_rgba(0,0,0,0.45)]",
        !open && "hidden",
      )}
      aria-label="Case history"
    >
      <div className="flex h-9 shrink-0 items-center justify-between border-b border-line px-3">
        <span className="text-[11px] font-medium tracking-[0.12em] text-zinc-500">
          CASES <span className="num text-zinc-600">{jobs.length}</span>
        </span>
        <button
          type="button"
          onClick={onRefresh}
          className="rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200"
          aria-label="Refresh case list"
          title="Refresh"
        >
          <RefreshCw size={12} className={cn(loading && "animate-spin")} />
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {error && (
          <div className="m-2 rounded border border-warning/40 bg-warning/10 px-2.5 py-2 text-[11px] text-warning">
            {error}
          </div>
        )}
        {!error && jobs.length === 0 && !loading && (
          <div className="px-3 py-6 text-center text-[12px] text-zinc-600">
            No audited bills yet.
          </div>
        )}
        <ul className="py-1">
          {jobs.map((job) => {
            const active = job.job_id === activeJobId;
            const overcharged = job.status === "COMPLETED" && isPositive(job.total_overcharge);
            const confirming = confirmId === job.job_id;
            return (
              <li key={job.job_id} className="group relative">
                <button
                  type="button"
                  onClick={() => onSelect(job.job_id)}
                  className={cn(
                    "flex w-full flex-col gap-1 border-l-2 border-transparent py-2 pr-9 pl-2.5 text-left hover:bg-hover",
                    active && "border-l-zinc-300 bg-elevated hover:bg-elevated",
                  )}
                  aria-current={active ? "true" : undefined}
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <span className={cn("size-1.5 shrink-0 rounded-full", caseDot(job))} />
                    <span
                      className={cn(
                        "truncate text-[12px] font-medium",
                        active ? "text-zinc-50" : "text-zinc-300",
                      )}
                      title={job.vendor_name ?? job.filename}
                    >
                      {job.vendor_name ?? job.filename}
                    </span>
                  </span>
                  <span className="flex min-w-0 items-center gap-1.5 pl-3.5 text-[11px] text-zinc-500">
                    <FileText size={10} className="shrink-0" />
                    <span className="truncate" title={job.filename}>
                      {job.filename}
                    </span>
                  </span>
                  <span className="flex items-center justify-between gap-2 pl-3.5">
                    <span className="num text-[11px] text-zinc-400">
                      {job.status === "COMPLETED"
                        ? formatMoney(job.total_billed, job.currency)
                        : statusLabel(job)}
                    </span>
                    {overcharged ? (
                      <span className="num rounded-sm border border-critical/40 bg-critical/10 px-1.5 text-[10.5px] leading-4 text-critical">
                        +{formatMoney(job.total_overcharge, job.currency)}
                      </span>
                    ) : (
                      <span className="num text-[10.5px] text-zinc-600">
                        {formatRelativeTime(job.created_at, now)}
                      </span>
                    )}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => void handleDelete(job.job_id)}
                  disabled={deletingId === job.job_id}
                  className={cn(
                    "absolute top-2 right-2 rounded px-1 py-0.5 text-[10px] text-zinc-500 opacity-0 group-hover:opacity-100 hover:bg-critical/10 hover:text-critical focus-visible:opacity-100",
                    (confirming || deletingId === job.job_id) && "opacity-100",
                    confirming && "bg-critical/10 text-critical",
                  )}
                  aria-label={confirming ? "Confirm delete" : `Delete ${job.filename}`}
                  title={confirming ? "Click again to delete" : "Delete case"}
                >
                  {confirming ? "Delete?" : <Trash size={12} />}
                </button>
              </li>
            );
          })}
        </ul>
      </div>

      <div className="flex h-8 shrink-0 items-center gap-3 border-t border-line px-3 text-[10.5px] text-zinc-600">
        <span className="flex items-center gap-1">
          <span className="size-1.5 rounded-full bg-critical" /> Overcharge
        </span>
        <span className="flex items-center gap-1">
          <span className="size-1.5 rounded-full bg-verified" /> Fair
        </span>
        <span className="flex items-center gap-1">
          <span className="size-1.5 rounded-full bg-warning" /> Failed
        </span>
      </div>
    </aside>
  );
}
