"use client";

import {
  ArrowRight,
  FileCheck2,
  FileImage,
  FileText,
  FlaskConical,
  LoaderCircle,
  Scale,
  Upload,
  X,
  type LucideIcon,
} from "lucide-react";
import { useCallback, useId, useRef, useState, type DragEvent, type FormEvent } from "react";

import { ApiError, uploadBill } from "@/lib/api";
import { formatBytes } from "@/lib/format";
import { SAMPLE_CASES } from "@/lib/samples";
import { cn } from "@/lib/utils";
import type { JobUploadResponse, SamplePreset } from "@/types/forensics";

const MAX_UPLOAD_MB = (() => {
  const configured = Number.parseInt(process.env.NEXT_PUBLIC_MAX_UPLOAD_MB ?? "", 10);
  return Number.isFinite(configured) && configured > 0 ? configured : 20;
})();
const MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024;

const ACCEPTED_TYPES: Readonly<Record<string, string>> = {
  "application/pdf": "PDF",
  "image/png": "PNG",
  "image/jpeg": "JPEG",
  "image/webp": "WEBP",
};
const ACCEPTED_EXTENSIONS = [".pdf", ".png", ".jpg", ".jpeg", ".webp"];
const ACCEPT_ATTRIBUTE = [...Object.keys(ACCEPTED_TYPES), ...ACCEPTED_EXTENSIONS].join(",");
const CURRENCIES = ["INR", "USD"] as const;

/** Client-side gate; the backend re-checks size and magic bytes authoritatively. */
export function validateBillFile(file: File): string | null {
  const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  const typeOk = file.type in ACCEPTED_TYPES || ACCEPTED_EXTENSIONS.includes(extension);
  if (!typeOk) return `Unsupported file type. Upload a PDF, PNG, JPG or WEBP bill.`;
  if (file.size === 0) return "The file is empty.";
  if (file.size > MAX_UPLOAD_BYTES) {
    return `File is ${formatBytes(file.size)}; the limit is ${MAX_UPLOAD_MB} MB.`;
  }
  return null;
}

interface UploadDropzoneProps {
  onUploaded: (response: JobUploadResponse) => void;
  /** Dense variant for the upload dialog. */
  variant?: "panel" | "dialog";
  onCancel?: () => void;
  /** Panel variant only: queue a server-rendered sample bill through the real pipeline. */
  onLaunchSample?: (preset: SamplePreset) => Promise<void>;
  /** Panel variant only: cases on file, shown beside the "New audit case" caption. */
  caseCount?: number;
}

const PROCESS_STEPS: ReadonlyArray<{ step: string; title: string; detail: string; Icon: LucideIcon }> = [
  { step: "01", title: "Upload Bill", detail: "PDF or phone photo of any itemized invoice", Icon: Upload },
  { step: "02", title: "Deterministic Audit", detail: "Matched against NPPA, CGHS & OEM price ceilings", Icon: Scale },
  { step: "03", title: "Recover Overcharges", detail: "Inspect visual proof & export a cited dispute notice", Icon: FileCheck2 },
];

/** First-run orientation: what the product does, in one title, one sentence and three steps. */
function ProductOrientation() {
  return (
    <header className="flex flex-col gap-3">
      <div className="flex flex-col gap-1.5">
        <h1 className="text-[17px] leading-snug font-semibold tracking-[-0.01em] text-zinc-50">
          Forensic Audit Engine for Medical, Pharmacy &amp; Repair Bills
        </h1>
        <p className="max-w-[60ch] text-[12.5px] leading-relaxed text-zinc-400">
          Detect illegal price-ceiling markups, duplicate billing, unbundled consumables, and GST slab errors using
          deterministic rate-schedule verification.
        </p>
      </div>
      <ol className="grid grid-cols-1 gap-px overflow-hidden rounded-md border border-line bg-line sm:grid-cols-3">
        {PROCESS_STEPS.map(({ step, title, detail, Icon }) => (
          <li key={step} className="inset-hairline flex gap-2.5 bg-panel px-3 py-2.5">
            <span className="num pt-px text-[11px] text-zinc-600">{step}</span>
            <span className="flex min-w-0 flex-col gap-0.5">
              <span className="flex items-center gap-1.5 text-[12px] font-medium text-zinc-100">
                <Icon size={12} className="shrink-0 text-zinc-500" />
                {title}
              </span>
              <span className="text-[11px] leading-snug text-zinc-500">{detail}</span>
            </span>
          </li>
        ))}
      </ol>
    </header>
  );
}

function SampleCaseLauncher({ onLaunch }: { onLaunch: (preset: SamplePreset) => Promise<void> }) {
  const [pending, setPending] = useState<SamplePreset | null>(null);
  const [error, setError] = useState<string | null>(null);

  const launch = async (preset: SamplePreset) => {
    if (pending) return;
    setPending(preset);
    setError(null);
    try {
      await onLaunch(preset);
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : "Could not start the sample audit.");
    } finally {
      setPending(null);
    }
  };

  return (
    <section aria-labelledby="sample-cases-title" className="flex flex-col gap-2.5">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <span id="sample-cases-title" className="flex items-center gap-1.5 text-[12.5px] font-medium text-zinc-200">
          <FlaskConical size={13} className="text-zinc-500" />
          No bill handy? Launch a 1-click live forensic demo:
        </span>
        <span className="num rounded-sm border border-line bg-well px-1.5 py-px text-[10px] tracking-wide text-zinc-500">
          Runs full extraction + RRF + Rule Engine
        </span>
        <span className="hidden h-px min-w-6 flex-1 bg-line sm:block" />
      </div>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
        {SAMPLE_CASES.map((sample) => {
          const busy = pending === sample.preset;
          return (
            <button
              key={sample.preset}
              type="button"
              disabled={pending !== null}
              onClick={() => void launch(sample.preset)}
              aria-label={`Run live demo: ${sample.title}. ${sample.description}`}
              className={cn(
                "group inset-hairline flex min-h-[176px] flex-col gap-2 rounded-md border border-line bg-surface p-3 text-left transition-colors",
                "hover:border-line-strong hover:bg-active active:translate-y-px",
                "focus-visible:border-zinc-400 focus-visible:outline-none disabled:cursor-wait",
                pending !== null && !busy && "opacity-50",
              )}
            >
              <span className="flex items-baseline justify-between gap-2">
                <span className="text-[12.5px] leading-snug font-medium text-zinc-100">{sample.title}</span>
                <span className="num shrink-0 text-[10px] tracking-wide text-zinc-600">
                  {sample.violations.length} TRAPS
                </span>
              </span>
              <span className="text-[11.5px] leading-snug text-zinc-400">{sample.description}</span>
              <ul className="mt-auto flex flex-col gap-0.5">
                {sample.violations.map((violation) => (
                  <li key={violation} className="flex items-center gap-1.5 text-[11px] text-zinc-500">
                    <span className="size-1 shrink-0 rounded-full bg-zinc-600" />
                    <span className="truncate">{violation}</span>
                  </li>
                ))}
              </ul>
              <span className="flex items-center justify-between gap-2 border-t border-line pt-2">
                <span className="truncate text-[10.5px] text-zinc-600" title={sample.vendor}>
                  {sample.vendor}
                </span>
                <span
                  className={cn(
                    "flex shrink-0 items-center gap-1 text-[11.5px] font-medium",
                    busy ? "text-zinc-400" : "text-zinc-300 group-hover:text-zinc-50",
                  )}
                >
                  {busy ? (
                    <>
                      <LoaderCircle size={12} className="animate-spin" /> Queuing…
                    </>
                  ) : (
                    <>
                      Run Live Demo
                      <ArrowRight size={12} className="transition-transform group-hover:translate-x-0.5" />
                    </>
                  )}
                </span>
              </span>
            </button>
          );
        })}
      </div>
      <p className="text-[11px] leading-relaxed text-zinc-600">
        Each card renders a synthetic PDF on the server and queues it through the same worker pipeline as an
        upload: line-item extraction, the hybrid pg_trgm + pgvector resolver, and the 7-rule engine.
      </p>
      {error && (
        <div role="alert" className="rounded border border-warning/40 bg-warning/10 px-2.5 py-2 text-[12px] text-warning">
          {error}
        </div>
      )}
    </section>
  );
}

export function UploadDropzone({
  onUploaded,
  variant = "panel",
  onCancel,
  onLaunchSample,
  caseCount,
}: UploadDropzoneProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const dragDepth = useRef(0);
  const ids = useId();
  const [file, setFile] = useState<File | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [admissionDays, setAdmissionDays] = useState("");
  const [currency, setCurrency] = useState<(typeof CURRENCIES)[number]>("INR");
  const [force, setForce] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const accept = useCallback((candidate: File | undefined) => {
    if (!candidate) return;
    const problem = validateBillFile(candidate);
    setError(problem);
    setFile(problem ? null : candidate);
  }, []);

  const onDragEnter = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    dragDepth.current += 1;
    setDragOver(true);
  };
  const onDragLeave = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (dragDepth.current === 0) setDragOver(false);
  };
  const onDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    dragDepth.current = 0;
    setDragOver(false);
    if (event.dataTransfer.files.length > 1) {
      setError("Drop one bill at a time.");
      return;
    }
    accept(event.dataTransfer.files[0]);
  };

  const admissionError = (() => {
    if (admissionDays.trim() === "") return null;
    if (!/^\d+$/.test(admissionDays.trim())) return "Whole days only.";
    const days = Number.parseInt(admissionDays, 10);
    return days >= 1 && days <= 365 ? null : "Between 1 and 365.";
  })();

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!file || admissionError || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const response = await uploadBill(file, {
        admissionDays: admissionDays.trim() ? Number.parseInt(admissionDays, 10) : null,
        currency,
        force,
      });
      setFile(null);
      setForce(false);
      onUploaded(response);
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : "Upload failed.");
    } finally {
      setSubmitting(false);
    }
  };

  const FileIcon = file?.type === "application/pdf" ? FileText : FileImage;

  const form = (
    <form
      onSubmit={(event) => void submit(event)}
      className={cn("flex w-full flex-col gap-3", variant === "panel" && "max-w-2xl")}
    >
      <div
        role="button"
        tabIndex={0}
        onClick={() => inputRef.current?.click()}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            inputRef.current?.click();
          }
        }}
        onDragEnter={onDragEnter}
        onDragOver={(event) => event.preventDefault()}
        onDragLeave={onDragLeave}
        onDrop={onDrop}
        aria-label="Choose or drop a bill file"
        className={cn(
          "relative flex cursor-pointer flex-col items-center justify-center gap-3 rounded-md border border-dashed border-line-strong bg-canvas px-6 text-center transition-colors",
          variant === "panel" ? "h-40" : "h-44",
          "hover:border-zinc-500 hover:bg-hover",
          dragOver && "border-zinc-300 border-solid bg-elevated",
        )}
      >
        {/* Registration marks: a scanner-bed feel without decoration */}
        {["top-2 left-2 border-t border-l", "top-2 right-2 border-t border-r", "bottom-2 left-2 border-b border-l", "bottom-2 right-2 border-b border-r"].map(
          (position) => (
            <span
              key={position}
              className={cn("absolute size-3 border-zinc-600", position, dragOver && "border-zinc-300")}
            />
          ),
        )}
        <input
          ref={inputRef}
          type="file"
          accept={ACCEPT_ATTRIBUTE}
          className="hidden"
          onChange={(event) => {
            accept(event.target.files?.[0]);
            event.target.value = "";
          }}
        />
        {file ? (
          <div className="flex w-full max-w-sm items-center gap-3 rounded border border-line bg-panel px-3 py-2.5 text-left">
            <FileIcon size={18} className="shrink-0 text-zinc-400" />
            <div className="min-w-0 flex-1">
              <div className="truncate text-[12px] font-medium text-zinc-100">{file.name}</div>
              <div className="num text-[11px] text-zinc-500">
                {ACCEPTED_TYPES[file.type] ?? "Document"} · {formatBytes(file.size)}
              </div>
            </div>
            <button
              type="button"
              onClick={(event) => {
                event.stopPropagation();
                setFile(null);
              }}
              className="rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200"
              aria-label="Remove file"
            >
              <X size={13} />
            </button>
          </div>
        ) : (
          <>
            <span className="flex size-9 items-center justify-center rounded border border-line bg-panel text-zinc-400">
              <Upload size={16} />
            </span>
            <div className="space-y-1">
              <div className="text-[13px] font-medium text-zinc-200">
                {dragOver ? "Release to load the bill" : "Drop an itemized bill or click to browse"}
              </div>
              <div className="num text-[11px] text-zinc-500">
                PDF · PNG · JPG · WEBP — max {MAX_UPLOAD_MB} MB
              </div>
            </div>
          </>
        )}
      </div>

      <div className="grid grid-cols-[1fr_1fr] items-start gap-2 sm:grid-cols-[1fr_1fr_auto]">
        <label className="flex flex-col gap-1" htmlFor={`${ids}-days`}>
          <span className="text-[11px] tracking-wide text-zinc-500">Admission days</span>
          <input
            id={`${ids}-days`}
            aria-describedby={`${ids}-days-hint`}
            type="number"
            inputMode="numeric"
            min={1}
            max={365}
            placeholder="From bill"
            value={admissionDays}
            onChange={(event) => setAdmissionDays(event.target.value)}
            className={cn(
              "num h-8 rounded border border-line bg-canvas px-2 text-[12px] text-zinc-100 placeholder:text-zinc-600 focus:border-zinc-500 focus:outline-none",
              admissionError && "border-warning/60",
            )}
          />
          {admissionError ? (
            <span id={`${ids}-days-hint`} className="text-[10.5px] leading-snug text-warning">
              {admissionError}
            </span>
          ) : (
            <span id={`${ids}-days-hint`} className="text-[10.5px] leading-snug text-zinc-600">
              Optional — enables ICU/room day inflation checks
            </span>
          )}
        </label>
        <label className="flex flex-col gap-1" htmlFor={`${ids}-currency`}>
          <span className="text-[11px] tracking-wide text-zinc-500">Currency</span>
          <select
            id={`${ids}-currency`}
            value={currency}
            onChange={(event) => setCurrency(event.target.value as (typeof CURRENCIES)[number])}
            className="num h-8 rounded border border-line bg-canvas px-2 text-[12px] text-zinc-100 focus:border-zinc-500 focus:outline-none"
          >
            {CURRENCIES.map((code) => (
              <option key={code} value={code}>
                {code} {code === "INR" ? "₹" : "$"}
              </option>
            ))}
          </select>
        </label>
        <div className="col-span-2 flex flex-col gap-1 sm:col-span-1">
          <span aria-hidden="true" className="hidden text-[11px] sm:block">
            &nbsp;
          </span>
          <label className="flex h-8 cursor-pointer items-center gap-2 rounded border border-line bg-canvas px-2.5 select-none">
            <input
              type="checkbox"
              checked={force}
              onChange={(event) => setForce(event.target.checked)}
              aria-describedby={`${ids}-force-hint`}
              className="size-3.5 accent-zinc-200"
            />
            <span className="text-[12px] text-zinc-300">Force re-audit</span>
          </label>
          <span id={`${ids}-force-hint`} className="text-[10.5px] leading-snug text-zinc-600">
            Bypass SHA-256 cache
          </span>
        </div>
      </div>

      {error && (
        <div
          role="alert"
          className="rounded border border-warning/40 bg-warning/10 px-2.5 py-2 text-[12px] text-warning"
        >
          {error}
        </div>
      )}

      <div className="flex items-center justify-end gap-2">
        {onCancel && (
          <button
            type="button"
            onClick={onCancel}
            className="h-8 rounded border border-line px-3 text-[12px] text-zinc-400 hover:bg-hover hover:text-zinc-200"
          >
            Cancel
          </button>
        )}
        <button
          type="submit"
          disabled={!file || !!admissionError || submitting}
          className="flex h-8 items-center gap-2 rounded bg-zinc-100 px-3.5 text-[12px] font-medium text-zinc-950 hover:bg-white disabled:cursor-not-allowed disabled:bg-zinc-800 disabled:text-zinc-500"
        >
          {submitting && <LoaderCircle size={13} className="animate-spin" />}
          {submitting ? "Uploading…" : "Run forensic audit"}
        </button>
      </div>
    </form>
  );

  if (variant !== "panel") return form;
  return (
    <div className="flex w-full max-w-2xl flex-col gap-6">
      <ProductOrientation />
      <div className="flex flex-col gap-2.5">
        <div className="flex items-baseline justify-between">
          <span className="text-[11px] font-medium tracking-[0.12em] text-zinc-500">NEW AUDIT CASE</span>
          {caseCount !== undefined && (
            <span className="num text-[11px] text-zinc-600">{caseCount} cases on file</span>
          )}
        </div>
        {form}
      </div>
      {onLaunchSample && <SampleCaseLauncher onLaunch={onLaunchSample} />}
    </div>
  );
}
