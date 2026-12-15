"use client";

import { ArrowRightLeft, CornerDownLeft, FileText, FlaskConical, LoaderCircle, Plus, Search } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from "react";

import { WORKSPACE_MODES, type WorkspaceMode } from "@/components/TopCommandBar";
import { ApiError } from "@/lib/api";
import { formatMoney, formatRelativeTime, isPositive, shortId } from "@/lib/format";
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

type Group = "Actions" | "Live samples" | "Cases";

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

const GROUP_ORDER: readonly Group[] = ["Actions", "Live samples", "Cases"];

function matches(command: PaletteCommand, terms: string[]): boolean {
  const haystack = `${command.label} ${command.keywords}`.toLowerCase();
  return terms.every((term) => haystack.includes(term));
}

/** Ctrl/⌘ K overlay: jump to a case, launch a sample audit or switch workspace. */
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
    inputRef.current?.focus();
  }, []);

  const commands = useMemo<PaletteCommand[]>(() => {
    const actions: PaletteCommand[] = [
      {
        id: "new-audit",
        group: "Actions",
        label: "New audit: upload a bill",
        keywords: "upload file pdf image new case",
        icon: <Plus size={14} />,
        hint: <kbd className="num text-[10.5px]">U</kbd>,
        run: onNewAudit,
      },
      ...WORKSPACE_MODES.filter(([key]) => key !== mode).map(
        ([key, label]): PaletteCommand => ({
          id: `mode-${key}`,
          group: "Actions",
          label: `Switch to ${label}`,
          keywords: key === "reference" ? "catalogue price schedule rrf resolver lab sku" : "workstation ledger audit cases",
          icon: <ArrowRightLeft size={14} />,
          run: () => onModeChange(key),
        }),
      ),
    ];
    const samples = SAMPLE_CASES.map(
      (sample): PaletteCommand => ({
        id: `sample-${sample.preset}`,
        group: "Live samples",
        label: `Run sample: ${sample.title}`,
        keywords: `${sample.preset} ${sample.vendor} ${sample.violations.join(" ")} demo`,
        icon: <FlaskConical size={14} />,
        hint: <span className="num text-[10.5px]">{sample.violations.length} violations</span>,
        run: () => onLaunchSample(sample.preset),
      }),
    );
    const cases = jobs.map(
      (job): PaletteCommand => ({
        id: `case-${job.job_id}`,
        group: "Cases",
        label: job.vendor_name ?? job.filename,
        keywords: `${job.filename} ${job.invoice_number ?? ""} ${job.job_id} ${shortId(job.job_id)} ${job.status}`,
        icon: <FileText size={14} />,
        hint: (
          <span className="flex items-center gap-2 text-[10.5px]">
            {job.status === "COMPLETED" ? (
              <span className={cn("num", isPositive(job.total_overcharge) ? "text-critical" : "text-verified")}>
                {formatMoney(job.total_overcharge, job.currency)}
              </span>
            ) : (
              <span className={cn("num", job.status === "FAILED" ? "text-warning" : "text-zinc-400")}>{job.status}</span>
            )}
            <span className="num text-zinc-600">{formatRelativeTime(job.created_at)}</span>
            {job.job_id === activeJobId && <span className="text-zinc-500">open</span>}
          </span>
        ),
        run: () => onOpenCase(job.job_id),
      }),
    );
    return [...actions, ...samples, ...cases];
  }, [jobs, activeJobId, mode, onOpenCase, onLaunchSample, onModeChange, onNewAudit]);

  const visible = useMemo(() => {
    const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
    const filtered = terms.length ? commands.filter((command) => matches(command, terms)) : commands;
    return GROUP_ORDER.flatMap((group) => filtered.filter((command) => command.group === group));
  }, [commands, query]);

  useEffect(() => setCursor(0), [query]);

  useEffect(() => {
    listRef.current
      ?.querySelector<HTMLElement>(`[data-index="${cursor}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [cursor]);

  const execute = async (command: PaletteCommand | undefined) => {
    if (!command || running) return;
    setError(null);
    setRunning(command.id);
    try {
      await command.run();
      onClose();
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : "The command failed.");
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
      className="overlay-in fixed inset-0 z-[60] flex items-start justify-center bg-black/60 p-4 pt-[12vh]"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        onKeyDown={onKeyDown}
        className="palette-in inset-hairline w-full max-w-[600px] overflow-hidden rounded-md border border-line-strong bg-surface shadow-[0_24px_64px_rgba(0,0,0,0.65)]"
      >
        <div className="flex h-11 items-center gap-2.5 border-b border-line px-3.5">
          <Search size={15} className="shrink-0 text-zinc-500" />
          <input
            ref={inputRef}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Search cases, run a sample audit, switch workspace…"
            spellCheck={false}
            role="combobox"
            aria-expanded="true"
            aria-controls="command-palette-list"
            aria-activedescendant={visible[cursor] ? `cmd-${visible[cursor].id}` : undefined}
            className="h-full min-w-0 flex-1 bg-transparent text-[13px] text-zinc-100 placeholder:text-zinc-600 focus:outline-none"
          />
          <kbd className="num rounded-sm border border-line bg-canvas px-1.5 text-[10px] text-zinc-500">Esc</kbd>
        </div>

        <ul id="command-palette-list" ref={listRef} role="listbox" className="max-h-[52vh] overflow-y-auto p-1.5">
          {visible.length === 0 && <li className="px-3 py-6 text-center text-[12px] text-zinc-500">No matching commands.</li>}
          {visible.map((command, index) => {
            const header = command.group !== lastGroup ? command.group : null;
            lastGroup = command.group;
            const active = index === cursor;
            return (
              <li key={command.id} role="presentation">
                {header && (
                  <div className="px-2.5 pt-2.5 pb-1 text-[10.5px] font-medium tracking-[0.12em] text-zinc-600 uppercase">
                    {header}
                  </div>
                )}
                <button
                  type="button"
                  id={`cmd-${command.id}`}
                  role="option"
                  aria-selected={active}
                  data-index={index}
                  onMouseMove={() => setCursor(index)}
                  onClick={() => void execute(command)}
                  className={cn(
                    "flex h-9 w-full items-center gap-2.5 rounded px-2.5 text-left text-[12.5px]",
                    active ? "bg-active text-zinc-50" : "text-zinc-300",
                  )}
                >
                  <span className={cn("shrink-0", active ? "text-zinc-200" : "text-zinc-500")}>
                    {running === command.id ? <LoaderCircle size={14} className="animate-spin" /> : command.icon}
                  </span>
                  <span className="min-w-0 flex-1 truncate">{command.label}</span>
                  {command.hint && <span className="shrink-0 text-zinc-500">{command.hint}</span>}
                  {active && <CornerDownLeft size={12} className="shrink-0 text-zinc-500" />}
                </button>
              </li>
            );
          })}
        </ul>

        {error && (
          <div role="alert" className="border-t border-line bg-warning/10 px-3.5 py-2 text-[12px] text-warning">
            {error}
          </div>
        )}
        <div className="flex h-8 items-center gap-4 border-t border-line px-3.5 text-[10.5px] text-zinc-600">
          <span>
            <kbd className="num">↑ ↓</kbd> navigate
          </span>
          <span>
            <kbd className="num">↵</kbd> run
          </span>
          <span className="ml-auto num">{visible.length} results</span>
        </div>
      </div>
    </div>
  );
}
