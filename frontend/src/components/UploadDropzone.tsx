"use client";

import { ArrowRight, CircleCheck, FileImage, FileText, Info, LoaderCircle, Upload } from "lucide-react";
import { Fragment, useCallback, useId, useRef, useState, type DragEvent, type FormEvent } from "react";

import { ApiError, uploadBill } from "@/lib/api";
import { formatBytes, formatMoneyWhole } from "@/lib/format";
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

const CHECKS = [
  "Price ceilings (NPPA / CGHS / OEM)",
  "Duplicate lines",
  "Unbundled consumables",
  "GST & tax slabs",
  "Stay duration",
  "Line & total arithmetic",
] as const;

/** Client-side gate; the backend re-checks size and file signature authoritatively. */
export function validateBillFile(file: File): string | null {
  const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  const typeOk = file.type in ACCEPTED_TYPES || ACCEPTED_EXTENSIONS.includes(extension);
  if (!typeOk) return `“${file.name}” is not a supported file. Upload a PDF, PNG, JPG or WEBP bill.`;
  if (file.size === 0) return `“${file.name}” is empty.`;
  if (file.size > MAX_UPLOAD_BYTES) {
    return `“${file.name}” is ${formatBytes(file.size)}. The limit is ${MAX_UPLOAD_MB} MB.`;
  }
  return null;
}

interface UploadDropzoneProps {
  onUploaded: (response: JobUploadResponse) => void;
  /** Queue a server-rendered sample invoice through the same pipeline as an upload. */
  onLaunchSample: (preset: SamplePreset) => Promise<void>;
}

// ---------------------------------------------------------------------------------------
// Sample invoices
// ---------------------------------------------------------------------------------------

function SampleInvoices({ onLaunch }: { onLaunch: (preset: SamplePreset) => Promise<void> }) {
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
    <section
      aria-labelledby="sample-invoices-title"
      className="overflow-hidden rounded-lg border border-white/[0.09] bg-surface lg:col-span-5"
    >
      <div className="flex items-center justify-between border-b border-line-subtle px-4 py-3">
        <h2 id="sample-invoices-title" className="text-[13px] font-medium text-fg">
          Sample Invoices
        </h2>
        <span className="text-[11px] text-fg-3">Live audit</span>
      </div>

      <ul className="divide-y divide-white/[0.06]">
        {SAMPLE_CASES.map((sample) => {
          const busy = pending === sample.preset;
          return (
            <li key={sample.preset}>
              <button
                type="button"
                disabled={pending !== null}
                onClick={() => void launch(sample.preset)}
                className="group flex w-full items-start justify-between gap-3 px-4 py-3.5 text-left transition-colors hover:bg-hover disabled:cursor-wait disabled:opacity-60 disabled:hover:bg-transparent"
              >
                <span className="flex min-w-0 flex-col gap-0.5">
                  <span className="text-[13px] font-medium text-fg">{sample.title}</span>
                  <span className="truncate text-[12px] text-fg-2" title={sample.vendor}>
                    {sample.vendor}
                  </span>
                  <span className="text-[11.5px] text-fg-3">
                    {sample.checks} · <span className="num">{sample.issueCount}</span> issues
                  </span>
                </span>
                <span className="flex shrink-0 items-center gap-2 pt-px">
                  <span
                    className="num text-[12.5px] text-critical"
                    title="Overcharge found in a verified run. The live audit recomputes it."
                  >
                    ~{formatMoneyWhole(sample.expectedOvercharge, "INR")}
                  </span>
                  {busy ? (
                    <LoaderCircle size={14} className="animate-spin text-fg-2" />
                  ) : (
                    <ArrowRight
                      size={14}
                      className="text-fg-3 transition-transform group-hover:translate-x-0.5 group-hover:text-fg"
                    />
                  )}
                </span>
              </button>
            </li>
          );
        })}
      </ul>

      {error && (
        <div role="alert" className="border-t border-critical-line bg-critical-soft px-4 py-2 text-[12px] text-fg">
          {error}
        </div>
      )}

      <p className="border-t border-line-subtle bg-band px-4 py-2.5 text-[11px] leading-relaxed text-fg-3">
        Generates a fresh PDF and runs the same extraction and audit pipeline as an uploaded bill.
      </p>
    </section>
  );
}

// ---------------------------------------------------------------------------------------
// New Audit screen
// ---------------------------------------------------------------------------------------

export function UploadDropzone({ onUploaded, onLaunchSample }: UploadDropzoneProps) {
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

  const browse = () => inputRef.current?.click();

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
    const value = admissionDays.trim();
    if (value === "") return null;
    if (!/^\d+$/.test(value)) return "Admission days must be a whole number.";
    const days = Number.parseInt(value, 10);
    return days >= 1 && days <= 365 ? null : "Admission days must be between 1 and 365.";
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
      setError(cause instanceof ApiError ? cause.message : "Upload failed. Check your connection and try again.");
    } finally {
      setSubmitting(false);
    }
  };

  const FileIcon = file?.type === "application/pdf" || file?.name.toLowerCase().endsWith(".pdf") ? FileText : FileImage;
  const ready = file !== null && !admissionError && !submitting;
  const problem = error ?? admissionError;

  return (
    <div className="mx-auto w-full max-w-[1040px] px-6 py-8 md:py-10">
      <header className="mb-6">
        <h1 className="text-[20px] font-medium tracking-[-0.02em] text-fg">New Audit</h1>
        <p className="mt-1 text-[13px] text-fg-2">
          Upload an itemized medical, pharmacy, or auto-repair bill to verify charges against scheduled ceiling rates.
        </p>
      </header>

      <div className="grid grid-cols-1 items-start gap-5 lg:grid-cols-12">
        <form
          onSubmit={(event) => void submit(event)}
          className="overflow-hidden rounded-lg border border-white/[0.09] bg-surface lg:col-span-7"
          aria-label="Upload a bill"
        >
          <div className="p-4">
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
            <div
              role="button"
              tabIndex={0}
              onClick={browse}
              onKeyDown={(event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  browse();
                }
              }}
              onDragEnter={onDragEnter}
              onDragOver={(event) => event.preventDefault()}
              onDragLeave={onDragLeave}
              onDrop={onDrop}
              aria-label={file ? `Selected ${file.name}. Choose a different file` : "Choose or drop a bill file"}
              className={cn(
                "flex min-h-[210px] cursor-pointer flex-col items-center justify-center rounded-md border border-dashed bg-recessed px-6 text-center transition-colors",
                dragOver
                  ? "border-verified/60 bg-verified/[0.04]"
                  : "border-white/[0.14] hover:border-white/[0.28]",
              )}
            >
              {file && !dragOver ? (
                <div
                  className="flex w-full max-w-[420px] items-center gap-3 rounded-md border border-line bg-surface px-3 py-2.5 text-left"
                  onClick={(event) => event.stopPropagation()}
                  role="presentation"
                >
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-md border border-line-subtle bg-recessed text-fg-2">
                    <FileIcon size={16} />
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col">
                    <span className="truncate text-[13px] font-medium text-fg" title={file.name}>
                      {file.name}
                    </span>
                    <span className="flex items-center gap-1.5 text-[12px] text-fg-3">
                      <span className="num">{formatBytes(file.size)}</span>
                      <CircleCheck size={12} className="text-verified" aria-label="Valid file" />
                      Ready to audit
                    </span>
                  </span>
                  <span className="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      onClick={browse}
                      className="h-7 rounded px-2 text-[12px] text-fg-2 transition-colors hover:bg-hover hover:text-fg"
                    >
                      Replace
                    </button>
                    <button
                      type="button"
                      onClick={() => setFile(null)}
                      className="h-7 rounded px-2 text-[12px] text-fg-2 transition-colors hover:bg-hover hover:text-fg"
                    >
                      Remove
                    </button>
                  </span>
                </div>
              ) : (
                <>
                  <span className="flex size-9 items-center justify-center rounded-md border border-white/[0.1] bg-surface text-fg-2">
                    <Upload size={16} />
                  </span>
                  <span className="mt-3 text-[13.5px] font-medium text-fg">
                    {dragOver ? "Release to attach file" : "Drop a bill here, or browse files"}
                  </span>
                  <span className="mt-1 text-[12px] text-fg-3">PDF, PNG, JPG, or WEBP up to {MAX_UPLOAD_MB} MB</span>
                </>
              )}
            </div>
          </div>

          {problem && (
            <div
              role="alert"
              className="mx-4 mb-4 rounded-md border border-critical-line bg-critical-soft px-3 py-2 text-[12px] leading-snug text-fg"
            >
              {problem}
            </div>
          )}

          <div className="flex flex-wrap items-end gap-3 border-t border-line-subtle bg-band px-4 py-3.5">
            <div className="flex flex-col gap-1">
              <label
                htmlFor={`${ids}-days`}
                className="flex items-center gap-1 text-[11px] text-fg-2"
                title="For inpatient hospital bills — checks billed ICU/room days against stay duration"
              >
                Admission days
                <Info size={11} className="text-fg-3" aria-hidden="true" />
              </label>
              <input
                id={`${ids}-days`}
                type="number"
                inputMode="numeric"
                min={1}
                max={365}
                placeholder="Optional"
                value={admissionDays}
                onChange={(event) => setAdmissionDays(event.target.value)}
                aria-invalid={admissionError ? true : undefined}
                title="For inpatient hospital bills — checks billed ICU/room days against stay duration"
                className={cn(
                  "num h-8 w-[108px] rounded border bg-recessed px-2.5 text-[12.5px] text-fg transition-colors placeholder:font-sans placeholder:text-fg-3 focus:border-line-strong focus:outline-none",
                  admissionError ? "border-critical/60" : "border-line",
                )}
              />
            </div>

            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-currency`} className="text-[11px] text-fg-2">
                Currency
              </label>
              <select
                id={`${ids}-currency`}
                value={currency}
                onChange={(event) => setCurrency(event.target.value as (typeof CURRENCIES)[number])}
                className="h-8 w-[104px] rounded border border-line bg-recessed pl-2.5 text-[12.5px] text-fg transition-colors focus:border-line-strong focus:outline-none"
              >
                {CURRENCIES.map((code) => (
                  <option key={code} value={code}>
                    {code} {code === "INR" ? "₹" : "$"}
                  </option>
                ))}
              </select>
            </div>

            <label
              className="flex h-8 cursor-pointer items-center gap-2 text-[12px] text-fg-2 select-none hover:text-fg"
              title="Re-run full audit even if this exact file was analyzed before"
            >
              <input
                type="checkbox"
                checked={force}
                onChange={(event) => setForce(event.target.checked)}
                className="size-3.5 rounded accent-[#EDEDEF]"
              />
              Skip cache
            </label>

            <button
              type="submit"
              disabled={!ready}
              title={file ? undefined : "Choose a bill first"}
              className={cn(
                "ml-auto flex h-8 items-center gap-2 rounded px-4 text-[12.5px] font-medium transition-colors",
                ready ? "bg-cta text-cta-fg hover:bg-cta-hover" : "cursor-not-allowed bg-white/[0.07] text-fg-3",
                submitting && "cursor-wait",
              )}
            >
              {submitting && <LoaderCircle size={13} className="animate-spin" />}
              {submitting ? "Uploading…" : "Run Audit"}
            </button>
          </div>
        </form>

        <SampleInvoices onLaunch={onLaunchSample} />
      </div>

      <div className="mt-5 flex flex-wrap items-center gap-x-2 gap-y-1.5 border-t border-white/[0.06] pt-4 text-[11.5px] text-fg-3">
        <span className="mr-2 font-medium text-fg-2">Checks performed</span>
        {CHECKS.map((check, index) => (
          <Fragment key={check}>
            {index > 0 && (
              <span className="text-fg-4" aria-hidden="true">
                ·
              </span>
            )}
            <span>{check}</span>
          </Fragment>
        ))}
      </div>
    </div>
  );
}
