"use client";

import { ArrowLeft, Check, ChevronRight, LoaderCircle, RotateCcw, Trash2, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { STAGE_PROGRESS, type ProgressTransport } from "@/lib/api";
import { formatElapsed } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { JobProgressEvent, JobStatus } from "@/types/forensics";

export interface TelemetryLogEntry {
  at: string;
  stage: string;
  status: JobStatus;
  progress: number;
  message: string | null;
}

interface PipelineTelemetryProps {
  /** Vendor (when known) or filename. */
  title: string;
  status: JobStatus;
  stage: string;
  progress: number;
  /** Last pipeline stage seen before FAILED, to mark where the run broke. */
  lastActiveStage: string | null;
  errorMessage: string | null;
  startedAt: string | null;
  finishedAt: string | null;
  transport: ProgressTransport;
  log: TelemetryLogEntry[];
  retrying: boolean;
  onRetry: () => void;
  onBack: () => void;
  onDelete: () => void;
}

const STAGES = [
  { key: "OCR_EXTRACTION", label: "Reading document" },
  { key: "STRUCTURED_PARSING", label: "Extracting line items" },
  { key: "ENTITY_RESOLUTION", label: "Matching rate schedules" },
  { key: "FORENSIC_AUDIT", label: "Auditing charges" },
] as const;

type StageState = "pending" | "active" | "done" | "failed";

function stageStates(status: JobStatus, stage: string, lastActiveStage: string | null): StageState[] {
  if (status === "COMPLETED") return STAGES.map(() => "done");
  const reference = status === "FAILED" ? lastActiveStage : stage;
  const activeIndex = STAGES.findIndex((candidate) => candidate.key === reference);
  return STAGES.map((_, index) => {
    // Unknown stage (e.g. a failed audit opened from history): blame no stage in particular.
    if (activeIndex === -1) return "pending";
    if (index < activeIndex) return "done";
    if (index === activeIndex) return status === "FAILED" ? "failed" : "active";
    return "pending";
  });
}

const TRANSPORT_LABEL: Record<ProgressTransport, string> = {
  connecting: "Connecting",
  sse: "Live",
  polling: "Polling",
  closed: "",
};

/**
 * Worker stage messages in plain words: the parser-mode suffix is dropped, and messages that
 * only restate implementation detail are not shown (the stage label already says it).
 */
function plainDetail(message: string): string | null {
  const trimmed = message.split("; parsing with")[0]?.trim() ?? "";
  if (!trimmed || /deterministic|forensic rules/i.test(trimmed)) return null;
  return trimmed.replace(/text regions/g, "text blocks").replace(/reference catalogue/g, "rate schedules");
}

/** A QUEUED job with no worker pick-up after this long gets a hint. */
const QUEUED_HINT_MS = 15_000;
/** The API accepts a retry of a QUEUED/PROCESSING job only after it has stalled this long. */
const STALLED_RETRY_MS = 5 * 60_000;

const TECHNICAL_MARKERS =
  /traceback|exception|error:|errors\.pydantic|https?:\/\/|\bitems\.\d|\bline \d+, in\b|sqlalchemy|asyncpg|redis|\[\d+\]|validation/i;

/** Known raw failure texts (older jobs, worker crashes) mapped to plain English. */
const FRIENDLY_FAILURES: ReadonlyArray<readonly [RegExp, string]> = [
  [/after \d+ attempts|validation|could not be read reliably/i, "The line items on this bill could not be read reliably. Please upload a clearer copy of the itemized bill."],
  [/enqueue|job queue|redis/i, "The background job queue was unavailable. Please try again shortly."],
  [/anthropic|api key|rate limit|claude/i, "The text-extraction service was unavailable. Please try again shortly."],
  [/timed out|timeout|took too long/i, "The audit took too long and was stopped. Please try again."],
  [/database|sqlalchemy|asyncpg/i, "A database error interrupted the audit. Please try again."],
];

/** Split a failure into a plain-English headline and optional technical detail. */
export function describeFailure(message: string | null): { headline: string; technical: string | null } {
  const raw = (message ?? "").trim();
  if (!raw) return { headline: "The audit stopped without reporting a reason. Please try again.", technical: null };
  const technical = TECHNICAL_MARKERS.test(raw) || raw.length > 240;
  if (!technical) return { headline: raw, technical: null };
  const friendly = FRIENDLY_FAILURES.find(([pattern]) => pattern.test(raw))?.[1];
  return {
    headline: friendly ?? "An unexpected error interrupted the audit. Please try again.",
    technical: raw,
  };
}

function StageGlyph({ state }: { state: StageState }) {
  if (state === "done") return <Check size={14} strokeWidth={2.25} className="text-verified" />;
  if (state === "failed") return <X size={14} strokeWidth={2.25} className="text-critical" />;
  if (state === "active") return <LoaderCircle size={14} className="animate-spin text-fg" />;
  return <span className="size-2 rounded-full border border-fg-4" />;
}

export function PipelineTelemetry({
  title,
  status,
  stage,
  progress,
  lastActiveStage,
  errorMessage,
  startedAt,
  finishedAt,
  transport,
  log,
  retrying,
  onRetry,
  onBack,
  onDelete,
}: PipelineTelemetryProps) {
  const failed = status === "FAILED";
  const running = status === "QUEUED" || status === "PROCESSING";
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 100);
    return () => clearInterval(timer);
  }, [running]);

  const startMs = startedAt ? Date.parse(startedAt) : Number.NaN;
  const endMs = running ? now : finishedAt ? Date.parse(finishedAt) : now;
  const elapsed = Number.isNaN(startMs) ? 0 : endMs - startMs;
  const states = stageStates(status, stage, lastActiveStage);
  const [showTechnical, setShowTechnical] = useState(false);
  const failure = describeFailure(errorMessage);
  const waitingForWorker = status === "QUEUED" && elapsed > QUEUED_HINT_MS;
  const stalled = running && elapsed > STALLED_RETRY_MS;
  const pct = Math.max(0, Math.min(100, failed ? (STAGE_PROGRESS[lastActiveStage ?? ""] ?? 0) : progress));

  /** The latest server message per stage, shown under that stage. */
  const details = useMemo(() => {
    const byStage = new Map<string, string>();
    for (const entry of log) {
      const detail = entry.message ? plainDetail(entry.message) : null;
      if (detail) byStage.set(entry.stage, detail);
    }
    return byStage;
  }, [log]);

  return (
    <div className="h-full min-h-0 overflow-y-auto px-4 pb-10">
      <section className="mx-auto mt-16 w-full max-w-[520px] overflow-hidden rounded-lg border border-white/[0.09] bg-surface">
        <header className="flex items-start justify-between gap-4 px-4 py-3.5">
          <div className="min-w-0">
            <h1 className="truncate text-[13px] font-medium text-fg" title={title}>
              {title}
            </h1>
            <p className="mt-0.5 text-[12px] text-fg-3">
              {failed ? "Audit stopped" : status === "QUEUED" ? "Waiting for a worker…" : "Auditing this bill…"}
            </p>
          </div>
          <div className="flex shrink-0 flex-col items-end gap-0.5">
            <span className="num text-[12px] text-fg-2">{formatElapsed(elapsed)}</span>
            {running && TRANSPORT_LABEL[transport] && (
              <span className="text-[11px] text-fg-3">{TRANSPORT_LABEL[transport]}</span>
            )}
          </div>
        </header>

        <div
          className="h-0.5 bg-white/[0.06]"
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={pct}
          aria-label="Audit progress"
        >
          <div
            className={cn("h-full transition-[width] duration-500", failed ? "bg-critical" : "bg-fg")}
            style={{ width: `${pct}%` }}
          />
        </div>

        {waitingForWorker && (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-line-subtle px-4 py-2.5">
            <p className="min-w-0 flex-1 text-[12px] leading-relaxed text-warning">
              Waiting for background worker — ensure the ARQ worker service is running.
            </p>
            {stalled && (
              <button
                type="button"
                onClick={onRetry}
                disabled={retrying}
                className="flex h-7 items-center gap-1.5 rounded border border-line px-2.5 text-[12px] text-fg transition-colors hover:border-line-strong hover:bg-hover disabled:cursor-wait disabled:opacity-60"
              >
                {retrying ? <LoaderCircle size={12} className="animate-spin" /> : <RotateCcw size={12} />}
                Try Again
              </button>
            )}
          </div>
        )}

        <ol className="divide-y divide-white/[0.06]">
          {STAGES.map((definition, index) => {
            const state = states[index] ?? "pending";
            const detail = details.get(definition.key);
            return (
              <li key={definition.key} className="flex items-start gap-3 px-4 py-3">
                <span className="flex size-4 shrink-0 items-center justify-center pt-0.5">
                  <StageGlyph state={state} />
                </span>
                <div className="min-w-0 flex-1">
                  <div
                    className={cn(
                      "text-[13px]",
                      state === "pending" ? "text-fg-3" : state === "failed" ? "text-critical" : "text-fg",
                    )}
                  >
                    {definition.label}
                  </div>
                  {detail && state !== "pending" && <div className="mt-0.5 text-[12px] text-fg-3">{detail}</div>}
                </div>
              </li>
            );
          })}
        </ol>

        {failed && (
          <div className="border-t border-line-subtle p-4">
            <div className="rounded-md border border-critical-line bg-critical-soft px-3 py-2.5">
              <div className="text-[12px] font-medium text-critical">The audit could not finish</div>
              <p className="mt-1 text-[12px] leading-relaxed break-words text-fg">{failure.headline}</p>
            </div>
            {failure.technical && (
              <div className="mt-2">
                <button
                  type="button"
                  onClick={() => setShowTechnical((open) => !open)}
                  aria-expanded={showTechnical}
                  className="flex items-center gap-1 rounded text-[12px] text-fg-3 transition-colors hover:text-fg"
                >
                  <ChevronRight
                    size={12}
                    className={cn("transition-transform duration-150", showTechnical && "rotate-90")}
                  />
                  Technical details
                </button>
                {showTechnical && (
                  <pre className="mt-1.5 max-h-40 overflow-auto rounded border border-line-subtle bg-recessed px-2.5 py-2 font-mono text-[11px] leading-relaxed break-words whitespace-pre-wrap text-fg-3">
                    {failure.technical}
                  </pre>
                )}
              </div>
            )}
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={onRetry}
                disabled={retrying}
                className="flex h-8 items-center gap-1.5 rounded bg-cta px-3 text-[12.5px] font-medium text-cta-fg transition-colors hover:bg-cta-hover disabled:cursor-wait disabled:opacity-60"
              >
                {retrying ? <LoaderCircle size={13} className="animate-spin" /> : <RotateCcw size={13} />}
                Try Again
              </button>
              <button
                type="button"
                onClick={onBack}
                className="flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12.5px] text-fg transition-colors hover:border-line-strong hover:bg-hover"
              >
                <ArrowLeft size={13} /> Back to New Audit
              </button>
              <button
                type="button"
                onClick={onDelete}
                className="ml-auto flex h-8 items-center gap-1.5 rounded px-2.5 text-[12.5px] text-fg-3 transition-colors hover:bg-hover hover:text-critical"
              >
                <Trash2 size={13} /> Delete
              </button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}

export function telemetryEntry(event: JobProgressEvent): TelemetryLogEntry {
  return {
    at: event.emitted_at,
    stage: event.current_stage,
    status: event.status,
    progress: event.progress_pct,
    message: event.message,
  };
}
