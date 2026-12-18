/**
 * Typed client for the Veritas Bill API (`backend/app/api/routes_jobs.py`).
 *
 * Requests go to same-origin `/api/v1/...`; `next.config.ts` rewrites them to the FastAPI
 * backend, so there is no CORS round-trip and SSE works through the same proxy.
 */

import type {
  AuditReportResponse,
  DisputeLetterResponse,
  HealthResponse,
  JobProgressEvent,
  JobStatus,
  JobSummary,
  JobUploadResponse,
  ReferenceItemOut,
  ReferenceItemQuery,
  ReferenceMatchRequest,
  ReferenceMatchResponse,
  SamplePreset,
  UploadOptions,
} from "@/types/forensics";
import { isTerminal } from "@/types/forensics";

export const API_BASE = "/api/v1";
const JOBS = `${API_BASE}/jobs`;
const REFERENCE = `${API_BASE}/reference`;

/** Mirrors `STAGE_PROGRESS` in `backend/app/worker/progress.py`. */
export const STAGE_PROGRESS: Readonly<Record<string, number>> = {
  UPLOADED: 0,
  QUEUED: 5,
  OCR_EXTRACTION: 15,
  STRUCTURED_PARSING: 40,
  ENTITY_RESOLUTION: 65,
  FORENSIC_AUDIT: 85,
  COMPLETED: 100,
  FAILED: 100,
};

export const POLL_INTERVAL_MS = 1500;
/** No SSE frame for this long while a job is active counts as a stalled stream. */
export const SSE_STALL_MS = 8000;

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

interface FastApiValidationIssue {
  loc?: (string | number)[];
  msg?: string;
}

/** Gateway and proxy failures carry an HTML or empty body: give them a plain message. */
const STATUS_MESSAGES: Readonly<Record<number, string>> = {
  413: "The file is too large to upload.",
  429: "Too many requests. Please wait a moment and try again.",
  500: "The audit backend is unreachable. Is the API running?",
  502: "The audit backend is unreachable. Is the API running?",
  503: "The audit service is temporarily unavailable. Please try again shortly.",
  504: "The audit backend took too long to respond. Please try again.",
};

/** Validator links (`https://errors.pydantic.dev/...`) never reach the user. */
function cleanMessage(text: string): string {
  return text
    .replace(/\s*For further information visit https?:\/\/\S+/gi, "")
    .replace(/https?:\/\/errors\.pydantic\.dev\/\S+/gi, "")
    .trim();
}

/** FastAPI errors are `{detail: string}` or `{detail: [{loc, msg}, ...]}` (422). */
async function errorFrom(response: Response): Promise<ApiError> {
  let message = STATUS_MESSAGES[response.status] ?? `${response.status} ${response.statusText}`.trim();
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && "detail" in body) {
      const detail = (body as { detail: unknown }).detail;
      if (typeof detail === "string" && detail.trim() !== "") {
        message = cleanMessage(detail);
      } else if (Array.isArray(detail) && detail.length > 0) {
        message = (detail as FastApiValidationIssue[])
          .map((issue) => {
            const field = issue.loc?.filter((part) => part !== "body").join(".");
            return field ? `${field}: ${issue.msg ?? "invalid"}` : (issue.msg ?? "invalid");
          })
          .join("; ");
        message = cleanMessage(message);
      }
    }
  } catch {
    // Non-JSON error body (e.g. the proxy could not reach the backend): keep the status message.
  }
  return new ApiError(response.status, message || `Request failed (${response.status}).`);
}

async function request<T>(input: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(input, { cache: "no-store", ...init });
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === "AbortError") throw cause;
    throw new ApiError(0, "Network error: the audit backend could not be reached.");
  }
  if (!response.ok) throw await errorFrom(response);
  if (response.status === 204) return undefined as T;
  try {
    return (await response.json()) as T;
  } catch {
    throw new ApiError(response.status, "The audit backend sent an unreadable response. Please try again.");
  }
}

// ---------------------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------------------

/** GET /health — database, Redis and extraction-mode status. */
export function getHealth(signal?: AbortSignal): Promise<HealthResponse> {
  return request<HealthResponse>(`${API_BASE}/health`, { signal });
}

/** POST /jobs/upload (multipart). Resolves for both 202 (queued) and 200 (cached). */
export function uploadBill(
  file: File,
  options: UploadOptions = {},
  signal?: AbortSignal,
): Promise<JobUploadResponse> {
  const form = new FormData();
  form.append("file", file, file.name);
  if (options.admissionDays != null) form.append("admission_days", String(options.admissionDays));
  form.append("currency", (options.currency ?? "INR").toUpperCase());
  form.append("force", options.force ? "true" : "false");
  return request<JobUploadResponse>(`${JOBS}/upload`, { method: "POST", body: form, signal });
}

/** GET /jobs — the 25 most recent jobs, newest first. */
export function listJobs(signal?: AbortSignal): Promise<JobSummary[]> {
  return request<JobSummary[]>(JOBS, { signal });
}

/** GET /jobs/{id} — full audit report (works for every status). */
export function getJobReport(jobId: string, signal?: AbortSignal): Promise<AuditReportResponse> {
  return request<AuditReportResponse>(`${JOBS}/${encodeURIComponent(jobId)}`, { signal });
}

/**
 * POST /jobs/{id}/retry — re-runs a failed (or stalled) audit from the stored document.
 * 404: the job was deleted · 409: completed or still running · 410: the file is gone.
 */
export function retryJob(jobId: string): Promise<JobUploadResponse> {
  return request<JobUploadResponse>(`${JOBS}/${encodeURIComponent(jobId)}/retry`, { method: "POST" });
}

/** DELETE /jobs/{id} — removes the job, its rows and the stored file. */
export function deleteJob(jobId: string): Promise<void> {
  return request<void>(`${JOBS}/${encodeURIComponent(jobId)}`, { method: "DELETE" });
}

/**
 * POST /jobs/samples/{preset} — renders a synthetic multi-violation bill on the server and
 * queues it through the real worker pipeline (202).
 */
export function createSampleJob(preset: SamplePreset, signal?: AbortSignal): Promise<JobUploadResponse> {
  return request<JobUploadResponse>(`${JOBS}/samples/${encodeURIComponent(preset)}`, {
    method: "POST",
    signal,
  });
}

/** GET /jobs/{id}/dispute-letter — deterministic dispute notice (400 until COMPLETED). */
export function getDisputeLetter(
  jobId: string,
  options: { polish?: boolean } = {},
  signal?: AbortSignal,
): Promise<DisputeLetterResponse> {
  const query = options.polish ? "?polish=true" : "";
  return request<DisputeLetterResponse>(
    `${JOBS}/${encodeURIComponent(jobId)}/dispute-letter${query}`,
    { signal },
  );
}

/** GET /reference/items — the seeded price schedule, filtered. */
export function listReferenceItems(
  query: ReferenceItemQuery = {},
  signal?: AbortSignal,
): Promise<ReferenceItemOut[]> {
  const params = new URLSearchParams();
  const q = query.q?.trim();
  if (q) params.set("q", q);
  if (query.category) params.set("category", query.category);
  if (query.limit != null) params.set("limit", String(query.limit));
  const encoded = params.toString();
  const suffix = encoded ? `?${encoded}` : "";
  return request<ReferenceItemOut[]>(`${REFERENCE}/items${suffix}`, { signal });
}

/** POST /reference/test-match — run the hybrid resolver on one raw description. */
export function testReferenceMatch(
  body: ReferenceMatchRequest,
  signal?: AbortSignal,
): Promise<ReferenceMatchResponse> {
  return request<ReferenceMatchResponse>(`${REFERENCE}/test-match`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
}

/** PNG render of one page (1-based). */
export function getPageImageUrl(jobId: string, pageNumber: number): string {
  return `${JOBS}/${encodeURIComponent(jobId)}/pages/${pageNumber}`;
}

/** The original uploaded document. */
export function getOriginalFileUrl(jobId: string): string {
  return `${JOBS}/${encodeURIComponent(jobId)}/file`;
}

/** Download the original upload as a `File` (used to re-run a failed audit with `force`). */
export async function fetchOriginalFile(jobId: string, filename: string): Promise<File> {
  let response: Response;
  try {
    response = await fetch(getOriginalFileUrl(jobId), { cache: "no-store" });
  } catch {
    throw new ApiError(0, "Network error: the audit backend could not be reached.");
  }
  if (!response.ok) throw await errorFrom(response);
  const blob = await response.blob();
  return new File([blob], filename, { type: blob.type || "application/octet-stream" });
}

// ---------------------------------------------------------------------------------------
// Live progress: SSE with polling fallback
// ---------------------------------------------------------------------------------------

export type ProgressTransport = "connecting" | "sse" | "polling" | "closed";

export interface JobEventHandlers {
  /** Every progress frame, from SSE or from polling. */
  onEvent: (event: JobProgressEvent) => void;
  /** The transport currently in use. */
  onTransportChange?: (transport: ProgressTransport) => void;
  /** Unrecoverable error (e.g. the job was deleted: 404). Delivery stops. */
  onError?: (error: ApiError) => void;
}

function isProgressEvent(value: unknown): value is JobProgressEvent {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.job_id === "string" &&
    typeof candidate.status === "string" &&
    typeof candidate.current_stage === "string"
  );
}

function eventFromReport(report: AuditReportResponse): JobProgressEvent {
  return {
    job_id: report.job_id,
    status: report.status,
    current_stage: report.current_stage,
    progress_pct: STAGE_PROGRESS[report.current_stage] ?? 0,
    message: null,
    error_message: report.error_message,
    emitted_at: report.updated_at ?? new Date().toISOString(),
  };
}

/**
 * Follow a job's progress. Opens `GET /jobs/{id}/events` (SSE); if the stream errors, or
 * stays silent for `SSE_STALL_MS` while the job is still active, it is closed and the
 * report is polled every 1.5 s instead. Delivery stops at COMPLETED / FAILED.
 *
 * Returns an unsubscribe function.
 */
export function subscribeToJobEvents(jobId: string, handlers: JobEventHandlers): () => void {
  let closed = false;
  let source: EventSource | null = null;
  let stallTimer: ReturnType<typeof setTimeout> | null = null;
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let pollAbort: AbortController | null = null;
  let lastStatus: JobStatus | null = null;

  const setTransport = (transport: ProgressTransport) => handlers.onTransportChange?.(transport);

  const stop = () => {
    if (closed) return;
    closed = true;
    source?.close();
    source = null;
    if (stallTimer) clearTimeout(stallTimer);
    if (pollTimer) clearTimeout(pollTimer);
    pollAbort?.abort();
    setTransport("closed");
  };

  const deliver = (event: JobProgressEvent) => {
    if (closed) return;
    lastStatus = event.status;
    handlers.onEvent(event);
    if (isTerminal(event.status)) stop();
  };

  const poll = async () => {
    if (closed) return;
    pollAbort = new AbortController();
    try {
      const report = await getJobReport(jobId, pollAbort.signal);
      deliver(eventFromReport(report));
    } catch (error) {
      if (closed) return;
      if (error instanceof ApiError && error.status === 404) {
        handlers.onError?.(error);
        stop();
        return;
      }
      // Transient (network blip, backend restart): keep polling.
    }
    if (!closed) pollTimer = setTimeout(poll, POLL_INTERVAL_MS);
  };

  const fallBackToPolling = () => {
    if (closed || pollTimer) return;
    source?.close();
    source = null;
    if (stallTimer) clearTimeout(stallTimer);
    setTransport("polling");
    void poll();
  };

  const armStallWatchdog = () => {
    if (stallTimer) clearTimeout(stallTimer);
    stallTimer = setTimeout(() => {
      if (!closed && (lastStatus === null || !isTerminal(lastStatus))) fallBackToPolling();
    }, SSE_STALL_MS);
  };

  if (typeof EventSource === "undefined") {
    fallBackToPolling();
    return stop;
  }

  setTransport("connecting");
  source = new EventSource(`${JOBS}/${encodeURIComponent(jobId)}/events`);
  source.onopen = () => {
    if (!closed) setTransport("sse");
  };
  source.onmessage = (message: MessageEvent<string>) => {
    armStallWatchdog();
    try {
      const parsed: unknown = JSON.parse(message.data);
      if (isProgressEvent(parsed)) deliver(parsed);
    } catch {
      // Malformed frame: ignore; the watchdog and polling cover lost updates.
    }
  };
  // EventSource would silently reconnect forever; switch to polling instead.
  source.onerror = () => fallBackToPolling();
  armStallWatchdog();

  return stop;
}
