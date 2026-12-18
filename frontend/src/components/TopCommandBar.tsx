"use client";

import { CircleHelp, PanelLeft, Plus, Search } from "lucide-react";
import { useEffect, useState } from "react";

import { cn } from "@/lib/utils";

/** The two top-level views. */
export type WorkspaceMode = "audit" | "reference";

export const WORKSPACE_MODES: ReadonlyArray<readonly [WorkspaceMode, string]> = [
  ["audit", "Audits"],
  ["reference", "Rate Schedules"],
];

interface TopCommandBarProps {
  mode: WorkspaceMode;
  onModeChange: (mode: WorkspaceMode) => void;
  onOpenPalette: () => void;
  /** Vendor or filename of the open audit, shown as a breadcrumb. */
  breadcrumb: string | null;
  /** Hidden on the New Audit screen itself, where it would point at the current page. */
  showNewAudit: boolean;
  onNewAudit: () => void;
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
  helpOpen: boolean;
  onOpenHelp: () => void;
}

/** Monochrome mark: a ledger sheet with a check cut into its lines. */
function VeritasMark() {
  return (
    <svg viewBox="0 0 18 18" className="size-[18px] shrink-0" aria-hidden="true">
      <rect x="1.5" y="1.5" width="15" height="15" rx="3" fill="none" stroke="#EDEDEF" strokeOpacity="0.55" />
      <path d="M5 6h8M5 9h3.5" stroke="#EDEDEF" strokeOpacity="0.55" strokeWidth="1.25" strokeLinecap="round" />
      <path d="M9 11.25l1.6 1.6 3-3.6" fill="none" stroke="#EDEDEF" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export function TopCommandBar({
  mode,
  onModeChange,
  onOpenPalette,
  breadcrumb,
  showNewAudit,
  onNewAudit,
  sidebarOpen,
  onToggleSidebar,
  helpOpen,
  onOpenHelp,
}: TopCommandBarProps) {
  // OS-aware key label only after mount, so server and client markup always match.
  const [shortcut, setShortcut] = useState("Ctrl K");
  useEffect(() => {
    if (/Mac|iPhone|iPad/.test(window.navigator.platform || window.navigator.userAgent)) setShortcut("⌘K");
  }, []);

  return (
    <header className="flex h-12 shrink-0 items-center gap-3 border-b border-line-subtle bg-chrome px-4">
      <button
        type="button"
        onClick={onToggleSidebar}
        className="-ml-1.5 flex size-7 shrink-0 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg"
        aria-label={sidebarOpen ? "Hide history" : "Show history"}
        aria-pressed={sidebarOpen}
        title={sidebarOpen ? "Hide history" : "Show history"}
      >
        <PanelLeft size={16} />
      </button>

      <div className="flex shrink-0 items-center gap-2">
        <VeritasMark />
        <span className="hidden text-[14px] font-medium tracking-[-0.015em] text-fg sm:inline">VeritasBill</span>
      </div>

      <span className="h-4 w-px shrink-0 bg-white/10" aria-hidden="true" />

      <nav role="tablist" aria-label="Workspace" className="flex h-full shrink-0 items-stretch gap-4">
        {WORKSPACE_MODES.map(([key, label]) => {
          const active = mode === key;
          return (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => onModeChange(key)}
              className={cn(
                "relative text-[13px] whitespace-nowrap transition-colors",
                active ? "text-fg" : "text-fg-2 hover:text-fg",
              )}
            >
              {label}
              {active && <span className="absolute inset-x-0 -bottom-px h-0.5 rounded-full bg-fg" />}
            </button>
          );
        })}
      </nav>

      <div className="flex min-w-0 flex-1 items-center">
        {breadcrumb && (
          <span className="hidden min-w-0 items-center gap-2 text-[13px] lg:flex">
            <span className="text-fg-4" aria-hidden="true">
              /
            </span>
            <span className="max-w-[260px] truncate text-fg-2" title={breadcrumb}>
              {breadcrumb}
            </span>
          </span>
        )}
      </div>

      <button
        type="button"
        onClick={onOpenPalette}
        className="hidden h-7 w-[210px] shrink-0 items-center justify-between rounded border border-white/[0.08] bg-recessed px-2.5 text-[12px] text-fg-3 transition-colors hover:border-white/[0.16] hover:text-fg-2 md:flex"
        aria-label="Search and commands"
      >
        <span className="flex items-center gap-2">
          <Search size={13} />
          Search…
        </span>
        <kbd className="num rounded-sm border border-line px-1 text-[11px] leading-4 text-fg-3">{shortcut}</kbd>
      </button>
      <button
        type="button"
        onClick={onOpenPalette}
        className="flex size-7 shrink-0 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg md:hidden"
        aria-label="Search and commands"
      >
        <Search size={15} />
      </button>

      <button
        type="button"
        onClick={onOpenHelp}
        className={cn(
          "flex size-7 shrink-0 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg",
          helpOpen && "bg-hover text-fg",
        )}
        aria-haspopup="dialog"
        aria-expanded={helpOpen}
        aria-label="How it works & shortcuts"
        title="How it works & shortcuts"
      >
        <CircleHelp size={15} />
      </button>

      {showNewAudit && (
        <button
          type="button"
          onClick={onNewAudit}
          className="flex h-7 shrink-0 items-center gap-1.5 rounded bg-cta px-2.5 text-[12.5px] font-medium text-cta-fg transition-colors hover:bg-cta-hover"
          title="New audit (U)"
        >
          <Plus size={14} strokeWidth={2.25} />
          <span className="hidden sm:inline">New Audit</span>
        </button>
      )}
    </header>
  );
}
