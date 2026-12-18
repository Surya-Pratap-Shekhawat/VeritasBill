"use client";

import { ArrowRight, FileText, LoaderCircle, Plus, Search, TableProperties } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from "react";

import { WORKSPACE_MODES, type WorkspaceMode } from "@/components/TopCommandBar";
import { ApiError } from "@/lib/api";
import { displayName, formatMoneyWhole, formatRelativeTime, isPositive, shortId } from "@/lib/format";
import { SAMPLE_CASES } from "@/lib/samples";
import { cn } from "@/lib/utils";
import type { JobSummary, SamplePreset } from "@/types/forensics";

interface CommandPaletteProps {
  onClose: () => void;
  jobs: JobSummary[];
  activeJobId: string | null;
  mode: WorkspaceMode;
  onOpenCase: (jobId: string) => void;
  onLaunchSample: (preset: SamplePreset) => Promise<void>;
  onModeChange: (mode: WorkspaceMode) => void;
  onNewAudit: () => void;
}

type Group = "Actions" | "Sample Invoices" | "History";

interface PaletteCommand {
  id: string;
  group: Group;
  label: string;
  /** Extra text matched by the search but not shown as the label. */
  keywords: string;
  hint?: ReactNode;
  icon: ReactNode;
  run: () => void | Promise<void>;
}

const GROUP_ORDER: readonly Group[] = ["Actions", "Sample Invoices", "History"];

function matches(command: PaletteCommand, terms: string[]): boolean {
  const haystack = `${command.label} ${command.keywords}`.toLowerCase();
  return terms.every((term) => haystack.includes(term));
}

function Keycap({ children }: { children: ReactNode }) {
  return (
    <kbd className="num rounded-sm border border-line px-1 text-[11px] leading-4 text-fg-3">{children}</kbd>
  );
}

/** Ctrl/⌘ K: jump to an audit, run a sample invoice or switch view. */
export function CommandPalette({
  onClose,
  jobs,
  activeJobId,
  mode,
  onOpenCase,
  onLaunchSample,
  onModeChange,
  onNewAudit,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const [running, setRunning] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    inputRef.current?.focus();
    return () => previous?.focus();
  }, []);

  const commands = useMemo<PaletteCommand[]>(() => {
    const actions: PaletteCommand[] = [
      {
        id: "new-audit",
        group: "Actions",
        label: "New audit",
        keywords: "upload file pdf image bill",
        icon: <Plus size={14} />,
        hint: <Keycap>U</Keycap>,
        run: onNewAudit,
      },
      ...WORKSPACE_MODES.filter(([key]) => key !== mode).map(
        ([key, label]): PaletteCommand => ({
          id: `mode-${key}`,
          group: "Actions",
          label: `Go to ${label}`,
          keywords: key === "reference" ? "catalog price ceiling sku match tester" : "audits ledger history",
          icon: <TableProperties size={14} />,
          run: () => onModeChange(key),
        }),
      ),
    ];
    const samples = SAMPLE_CASES.map(
      (sample): PaletteCommand => ({
        id: `sample-${sample.preset}`,
        group: "Sample Invoices",
        label: sample.title,
        keywords: `${sample.preset} ${sample.vendor} ${sample.checks} sample demo`,
        icon: <ArrowRight size={14} />,
        hint: <span className="text-[11px] text-fg-3">{sample.issueCount} issues</span>,
        run: () => onLaunchSample(sample.preset),
      }),
    );
    const history = jobs.map(
      (job): PaletteCommand => ({
        id: `case-${job.job_id}`,
        group: "History",
        label: job.vendor_name ? displayName(job.vendor_name) : job.filename,
        keywords: `${job.filename} ${job.invoice_number ?? ""} ${job.job_id} ${shortId(job.job_id)} ${job.status}`,
        icon: <FileText size={14} />,
        hint: (
          <span className="flex items-center gap-3 text-[11px]">
            {job.status === "COMPLETED" ? (
              isPositive(job.total_overcharge) ? (
                <span className="num text-critical">{formatMoneyWhole(job.total_overcharge, job.currency)} over</span>
              ) : (
                <span className="text-verified">Fair</span>
              )
            ) : (
              <span className={job.status === "FAILED" ? "text-critical" : "text-warning"}>
                {job.status === "FAILED" ? "Failed" : "Running"}
              </span>
            )}
            <span className="text-fg-3">{job.job_id === activeJobId ? "Open" : formatRelativeTime(job.created_at)}</span>
          </span>
        ),
        run: () => onOpenCase(job.job_id),
      }),
    );
    return [...actions, ...samples, ...history];
  }, [jobs, activeJobId, mode, onOpenCase, onLaunchSample, onModeChange, onNewAudit]);

  const visible = useMemo(() => {
    const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
    const filtered = terms.length ? commands.filter((command) => matches(command, terms)) : commands;
    return GROUP_ORDER.flatMap((group) => filtered.filter((command) => command.group === group));
  }, [commands, query]);

  useEffect(() => setCursor(0), [query]);

  useEffect(() => {
    listRef.current?.querySelector<HTMLElement>(`[data-index="${cursor}"]`)?.scrollIntoView({ block: "nearest" });
  }, [cursor]);

  const execute = async (command: PaletteCommand | undefined) => {
    if (!command || running) return;
    setError(null);
    setRunning(command.id);
    try {
      await command.run();
      onClose();
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : "That command failed.");
    } finally {
      setRunning(null);
    }
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        setCursor((index) => (visible.length ? (index + 1) % visible.length : 0));
        return;
      case "ArrowUp":
        event.preventDefault();
        setCursor((index) => (visible.length ? (index - 1 + visible.length) % visible.length : 0));
        return;
      case "Enter":
        event.preventDefault();
        void execute(visible[cursor]);
        return;
      case "Escape":
        event.preventDefault();
        onClose();
        return;
    }
  };

  let lastGroup: Group | null = null;

  return (
    <div
      className="fade-in fixed inset-0 z-[60] flex items-start justify-center bg-black/60 p-4 pt-[14vh]"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Search and commands"
        onKeyDown={onKeyDown}
        className="dialog-in w-full max-w-[540px] overflow-hidden rounded-lg border border-white/[0.12] bg-surface shadow-2xl"
      >
        <div className="flex h-11 items-center gap-2.5 border-b border-line-subtle px-3.5">
          <Search size={14} className="shrink-0 text-fg-3" />
          <input
            ref={inputRef}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Search audits, samples and actions…"
            spellCheck={false}
            role="combobox"
            aria-expanded="true"
            aria-controls="command-palette-list"
            aria-activedescendant={visible[cursor] ? `cmd-${visible[cursor].id}` : undefined}
            className="h-full min-w-0 flex-1 bg-transparent text-[13px] text-fg placeholder:text-fg-3 focus:outline-none"
          />
          <Keycap>Esc</Keycap>
        </div>

        <ul id="command-palette-list" ref={listRef} role="listbox" className="max-h-[52vh] overflow-y-auto p-1.5">
          {visible.length === 0 && <li className="px-3 py-8 text-center text-[12px] text-fg-3">No results</li>}
          {visible.map((command, index) => {
            const header = command.group !== lastGroup ? command.group : null;
            lastGroup = command.group;
            const active = index === cursor;
            return (
              <li key={command.id} role="presentation">
                {header && <div className="px-2.5 pt-2.5 pb-1 text-[11px] text-fg-3">{header}</div>}
                <button
                  type="button"
                  id={`cmd-${command.id}`}
                  role="option"
                  aria-selected={active}
                  data-index={index}
                  onMouseMove={() => setCursor(index)}
                  onClick={() => void execute(command)}
                  className={cn(
                    "flex h-9 w-full items-center gap-2.5 rounded px-2.5 text-left text-[13px]",
                    active ? "bg-selected text-fg" : "text-fg-2",
                  )}
                >
                  <span className={cn("shrink-0", active ? "text-fg" : "text-fg-3")}>
                    {running === command.id ? <LoaderCircle size={14} className="animate-spin" /> : command.icon}
                  </span>
                  <span className="min-w-0 flex-1 truncate">{command.label}</span>
                  {command.hint && <span className="shrink-0">{command.hint}</span>}
                </button>
              </li>
            );
          })}
        </ul>

        {error && (
          <div role="alert" className="border-t border-critical-line bg-critical-soft px-3.5 py-2 text-[12px] text-fg">
            {error}
          </div>
        )}
        <div className="flex h-8 items-center gap-4 border-t border-line-subtle px-3.5 text-[11px] text-fg-3">
          <span className="flex items-center gap-1.5">
            <Keycap>↑↓</Keycap> move
          </span>
          <span className="flex items-center gap-1.5">
            <Keycap>↵</Keycap> open
          </span>
        </div>
      </div>
    </div>
  );
}
