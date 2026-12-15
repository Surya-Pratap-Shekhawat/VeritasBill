"use client";

import { Check, LoaderCircle, OctagonX, RotateCcw, Trash, Upload } from "lucide-react";
import { useEffect, useState } from "react";

import { STAGE_PROGRESS, type ProgressTransport } from "@/lib/api";
import { formatElapsed, shortId } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { JobProgressEvent, JobStatus } from "@/types/forensics";

export interface TelemetryLogEntry {
  at: string;
  stage: string;
  status: JobStatus;
  progress: number;
}

interface PipelineTelemetryProps {
  jobId: string;
  filename: string;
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
  onUploadNew: () => void;
  onDelete: () => void;
}

const STAGES = [
  { key: "OCR_EXTRACTION", index: "01", title: "OCR & Deskew", detail: "Text layer or RapidOCR · CLAHE · skew correction" },
  { key: "STRUCTURED_PARSING", index: "02", title: "Structured Extraction", detail: "Line items, quantities, rates → Decimal contracts" },
  { key: "ENTITY_RESOLUTION", index: "03", title: "Hybrid RRF Resolution", detail: "Exact / alias · trigram ⊕ vector reciprocal-rank fusion" },
  { key: "FORENSIC_AUDIT", index: "04", title: "Forensic Rule Engine", detail: "7 deterministic rules · no-double-count rollup" },
] as const;

type StageState = "pending" | "active" | "done" | "failed";

function stageStates(status: JobStatus, stage: string, lastActiveStage: string | null): StageState[] {
  if (status === "COMPLETED") return STAGES.map(() => "done");
  const reference = status === "FAILED" ? lastActiveStage : stage;
  const activeIndex = STAGES.findIndex((candidate) => candidate.key === reference);
  return STAGES.map((_, index) => {
    // Unknown stage (e.g. a FAILED case opened from history): blame no stage in particular.
    if (activeIndex === -1) return "pending";
    if (index < activeIndex) return "done";
    if (index === activeIndex) return status === "FAILED" ? "failed" : "active";
    return "pending";
  });
}

const TRANSPORT_LABEL: Record<ProgressTransport, string> = {
  connecting: "CONNECTING",
  sse: "SSE · LIVE",
  polling: "POLLING · 1.5s",
  closed: "STREAM CLOSED",
};

export function PipelineTelemetry({
  jobId,
  filename,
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
  onUploadNew,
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
  const pct = Math.max(0, Math.min(100, failed ? (STAGE_PROGRESS[lastActiveStage ?? ""] ?? 0) : progress));

  return (
    <div className="flex h-full min-h-0 items-start justify-center overflow-y-auto p-4 sm:p-8">
      <section className="w-full max-w-2xl rounded-md border border-line bg-panel">
        <header className="flex items-center justify-between gap-3 border-b border-line px-4 py-3">
          <div className="min-w-0">
            <div className="text-[11px] font-medium tracking-[0.12em] text-zinc-500">
              {failed ? "PIPELINE HALTED" : status === "QUEUED" ? "QUEUED FOR WORKER" : "PIPELINE TELEMETRY"}
            </div>
            <div className="truncate text-[13px] font-medium text-zinc-100" title={filename}>
              {filename}
            </div>
          </div>
          <div className="flex shrink-0 flex-col items-end gap-0.5">
            <span className="num text-[18px] leading-none text-zinc-100">{formatElapsed(elapsed)}</span>
            <span className="num text-[10px] tracking-wider text-zinc-600">
              CASE {shortId(jobId)} · {TRANSPORT_LABEL[transport]}
            </span>
          </div>
        </header>

        {/* Progress rail */}
        <div className="relative h-0.5 overflow-hidden bg-line">
          <div
            className={cn("h-full transition-[width] duration-500 ease-out", failed ? "bg-warning" : "bg-zinc-200")}
            style={{ width: `${pct}%` }}
          />
          {running && (
            <div className="animate-telemetry-scan absolute inset-y-0 left-0 w-1/4 bg-zinc-400/40" />
          )}
        </div>

        <ol className="divide-y divide-line">
          {STAGES.map((definition, index) => {
            const state = states[index] ?? "pending";
            return (
              <li key={definition.key} className="flex items-center gap-4 px-4 py-3">
                <span
                  className={cn(
                    "num w-6 text-[12px]",
                    state === "pending" ? "text-zinc-700" : "text-zinc-400",
                    state === "failed" && "text-warning",
                  )}
                >
                  {definition.index}
                </span>
                <span
                  className={cn(
                    "flex size-5 shrink-0 items-center justify-center rounded-sm border",
                    state === "pending" && "border-line text-zinc-700",
                    state === "active" && "border-zinc-400 text-zinc-100",
                    state === "done" && "border-line-strong bg-elevated text-zinc-300",
                    state === "failed" && "border-warning/60 bg-warning/10 text-warning",
                  )}
                >
                  {state === "done" && <Check size={12} strokeWidth={2.5} />}
                  {state === "active" && <LoaderCircle size={12} className="animate-spin" />}
                  {state === "failed" && <OctagonX size={12} />}
                </span>
                <div className="min-w-0 flex-1">
                  <div
                    className={cn(
                      "text-[13px] font-medium",
                      state === "pending" ? "text-zinc-600" : "text-zinc-100",
                      state === "failed" && "text-warning",
                    )}
                  >
                    {definition.title}
                  </div>
                  <div className="truncate text-[11px] text-zinc-500">{definition.detail}</div>
                </div>
                <span className="num shrink-0 text-[11px] text-zinc-600">
                  {state === "done" ? "OK" : state === "active" ? "RUN" : state === "failed" ? "ERR" : "—"}
                </span>
              </li>
            );
          })}
        </ol>

        {failed && (
          <div className="border-t border-line px-4 py-3">
            <div className="mb-2 text-[11px] font-medium tracking-[0.12em] text-warning">ERROR</div>
            <pre className="num max-h-40 overflow-auto rounded border border-warning/30 bg-canvas px-3 py-2 text-[11.5px] leading-relaxed whitespace-pre-wrap text-zinc-300">
              {errorMessage ?? "The worker reported a failure without a message."}
            </pre>
            <div className="mt-3 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={onRetry}
                disabled={retrying}
                className="flex h-8 items-center gap-1.5 rounded bg-zinc-100 px-3 text-[12px] font-medium text-zinc-950 hover:bg-white disabled:bg-zinc-800 disabled:text-zinc-500"
              >
                {retrying ? <LoaderCircle size={13} className="animate-spin" /> : <RotateCcw size={13} />}
                Retry with force re-audit
              </button>
              <button
                type="button"
                onClick={onUploadNew}
                className="flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12px] text-zinc-300 hover:bg-hover"
              >
                <Upload size={13} /> Upload a different file
              </button>
              <button
                type="button"
                onClick={onDelete}
                className="flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12px] text-zinc-400 hover:border-critical/40 hover:text-critical"
              >
                <Trash size={13} /> Delete case
              </button>
            </div>
          </div>
        )}

        <div className="border-t border-line bg-canvas/40 px-4 py-2.5">
          <div className="mb-1.5 text-[10px] font-medium tracking-[0.12em] text-zinc-600">EVENT LOG</div>
          <ul className="num max-h-28 space-y-0.5 overflow-y-auto text-[11px]">
            {log.length === 0 && (
              <li className="text-zinc-600">
                {running ? "awaiting first worker event…" : "case loaded from history · no live events captured"}
              </li>
            )}
            {log.map((entry, index) => (
              <li key={`${entry.at}-${index}`} className="flex gap-3 text-zinc-500">
                <span className="text-zinc-600">{entry.at.slice(11, 23)}</span>
                <span className={cn("w-24", entry.status === "FAILED" ? "text-warning" : "text-zinc-400")}>
                  {entry.status}
                </span>
                <span className="flex-1 truncate text-zinc-300">{entry.stage}</span>
                <span className="text-zinc-500">{String(entry.progress).padStart(3, " ")}%</span>
              </li>
            ))}
          </ul>
        </div>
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
  };
}
