"use client";

import { CircleHelp, Command, PanelLeftClose, PanelLeftOpen, Plus, ScanLine } from "lucide-react";
import { useEffect, useState } from "react";

import { QuickGuideModal } from "@/components/QuickGuideModal";
import { formatDate, shortId } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { AuditReportResponse, JobStatus } from "@/types/forensics";

/** The two top-level views of the workstation. */
export type WorkspaceMode = "audit" | "reference";

export const WORKSPACE_MODES: ReadonlyArray<readonly [WorkspaceMode, string]> = [
  ["audit", "Audit Workstation"],
  ["reference", "Price Schedule & RRF Lab"],
];

interface TopCommandBarProps {
  mode: WorkspaceMode;
  onModeChange: (mode: WorkspaceMode) => void;
  onOpenPalette: () => void;
  report: AuditReportResponse | null;
  liveStatus: JobStatus | null;
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
  onUpload: () => void;
  shortcutsOpen: boolean;
  onToggleShortcuts: () => void;
}

function StatusDot({ status }: { status: JobStatus }) {
  return (
    <span
      className={cn(
        "inline-block size-1.5 shrink-0 rounded-full",
        status === "COMPLETED" && "bg-zinc-300",
        status === "FAILED" && "bg-warning",
        (status === "QUEUED" || status === "PROCESSING") && "animate-pulse bg-zinc-400",
      )}
    />
  );
}

export function TopCommandBar({
  mode,
  onModeChange,
  onOpenPalette,
  report,
  liveStatus,
  sidebarOpen,
  onToggleSidebar,
  onUpload,
  shortcutsOpen,
  onToggleShortcuts,
}: TopCommandBarProps) {
  const status = liveStatus ?? report?.status ?? null;
  const [isMac, setIsMac] = useState(false);
  useEffect(() => {
    setIsMac(/Mac|iPhone|iPad/.test(window.navigator.platform || window.navigator.userAgent));
  }, []);

  return (
    <header className="inset-hairline flex h-12 shrink-0 items-center gap-3 border-b border-line bg-panel px-3">
      <button
        type="button"
        onClick={onToggleSidebar}
        className="flex size-7 items-center justify-center rounded text-zinc-500 hover:bg-hover hover:text-zinc-200"
        aria-label={sidebarOpen ? "Collapse case history" : "Expand case history"}
        title={sidebarOpen ? "Collapse case history" : "Expand case history"}
      >
        {sidebarOpen ? <PanelLeftClose size={15} /> : <PanelLeftOpen size={15} />}
      </button>

      <div className="flex items-center gap-2 pr-1">
        <span className="flex size-6 items-center justify-center rounded border border-line-strong bg-raised text-zinc-100">
          <ScanLine size={13} strokeWidth={2.25} />
        </span>
        <span className="text-[12px] font-semibold tracking-[0.14em] text-zinc-100">
          VERITAS<span className="text-zinc-500">BILL</span>
        </span>
      </div>

      <div className="h-5 w-px bg-line" />

      {/* Mode tabs */}
      <nav role="tablist" aria-label="Workspace" className="flex h-7 shrink-0 items-center rounded border border-line bg-well p-0.5">
        {WORKSPACE_MODES.map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={mode === key}
            onClick={() => onModeChange(key)}
            className={cn(
              "h-full rounded-sm px-2.5 text-[12px] whitespace-nowrap transition-colors",
              mode === key
                ? "inset-hairline bg-active text-zinc-100"
                : "text-zinc-500 hover:bg-hover hover:text-zinc-300",
            )}
          >
            <span className="hidden md:inline">{label}</span>
            <span className="md:hidden">{key === "audit" ? "Audit" : "RRF Lab"}</span>
          </button>
        ))}
      </nav>

      {/* Active case metadata pill */}
      <div className="min-w-0 flex-1">
        {mode !== "audit" ? (
          <span className="hidden text-[12px] text-zinc-600 lg:inline">
            Reference catalogue · hybrid pg_trgm + pgvector resolver
          </span>
        ) : report ? (
          <div className="flex h-7 max-w-full min-w-0 items-center gap-2.5 overflow-hidden rounded border border-line bg-raised px-2.5 text-[12px] whitespace-nowrap">
            {status && <StatusDot status={status} />}
            <span className="truncate font-medium text-zinc-100" title={report.filename}>
              {report.vendor_name ?? report.filename}
            </span>
            {report.invoice_number && (
              <>
                <span className="hidden text-zinc-600 sm:inline">/</span>
                <span className="num hidden truncate text-zinc-400 sm:inline">
                  {report.invoice_number}
                </span>
              </>
            )}
            {report.invoice_date && (
              <>
                <span className="hidden text-zinc-600 md:inline">/</span>
                <span className="num hidden text-zinc-400 md:inline">
                  {formatDate(report.invoice_date)}
                </span>
              </>
            )}
            {report.admission_days != null && (
              <>
                <span className="hidden text-zinc-600 lg:inline">/</span>
                <span className="hidden text-zinc-400 lg:inline">
                  <span className="num">{report.admission_days}</span>d stay
                </span>
              </>
            )}
            <span className="hidden text-zinc-600 lg:inline">/</span>
            <span className="num hidden text-zinc-500 lg:inline">{report.currency}</span>
            <span className="num ml-auto hidden shrink-0 pl-2 text-[11px] text-zinc-600 xl:inline">
              CASE {shortId(report.job_id)}
            </span>
          </div>
        ) : (
          <span className="text-[12px] text-zinc-600">No case open</span>
        )}
      </div>

      <button
        type="button"
        onClick={onOpenPalette}
        className="flex h-7 items-center gap-2 rounded border border-line bg-well px-2 text-[12px] text-zinc-500 hover:bg-hover hover:text-zinc-200"
        aria-label="Open command palette"
        title="Command palette"
      >
        <span className="hidden lg:inline">Search cases, run samples…</span>
        <kbd className="num flex items-center gap-0.5 rounded-sm border border-line bg-canvas px-1 text-[10px] text-zinc-400">
          {isMac ? <Command size={10} /> : "Ctrl"}
          <span>K</span>
        </kbd>
      </button>

      <button
        type="button"
        onClick={onToggleShortcuts}
        className={cn(
          "flex h-7 items-center gap-1.5 rounded border border-line px-2 text-[12px] text-zinc-400 hover:bg-hover hover:text-zinc-200",
          shortcutsOpen && "bg-hover text-zinc-200",
        )}
        aria-haspopup="dialog"
        aria-expanded={shortcutsOpen}
        aria-label="How it works: workstation quick reference"
        title="How it works · pipeline, rules & shortcuts"
      >
        <CircleHelp size={14} />
        <span className="hidden xl:inline">How it works</span>
        <kbd className="num rounded-sm border border-line bg-canvas px-1 text-[10px] text-zinc-500">?</kbd>
      </button>
      {shortcutsOpen && <QuickGuideModal onClose={onToggleShortcuts} />}

      <button
        type="button"
        onClick={onUpload}
        className="flex h-7 items-center gap-1.5 rounded bg-zinc-100 px-2.5 text-[12px] font-medium text-zinc-950 hover:bg-white"
      >
        <Plus size={14} strokeWidth={2.5} />
        <span className="hidden sm:inline">New Audit</span>
      </button>
    </header>
  );
}
