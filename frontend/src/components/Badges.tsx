import { confidenceBand, formatConfidence, severityTone, verdictTone } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { DecimalString, Severity, VerdictStatus } from "@/types/forensics";

export function VerdictPill({ status, className }: { status: VerdictStatus; className?: string }) {
  const tone = verdictTone(status);
  return (
    <span
      className={cn(
        "inline-flex h-[18px] items-center gap-1 rounded-sm border px-1.5 text-[10.5px] font-medium tracking-wide whitespace-nowrap",
        tone.text,
        tone.bg,
        tone.border,
        className,
      )}
    >
      <span className={cn("size-1 rounded-full", tone.dot)} />
      {tone.label.toUpperCase()}
    </span>
  );
}

export function SeverityPill({ severity }: { severity: Severity }) {
  const tone = severityTone(severity);
  return (
    <span
      className={cn(
        "inline-flex h-[18px] items-center rounded-sm border px-1.5 text-[10.5px] font-medium tracking-wide",
        tone.text,
        tone.bg,
        tone.border,
      )}
    >
      {severity}
    </span>
  );
}

/** Neutral by design: colour is reserved for audit status, so confidence uses weight only. */
export function ConfidenceBadge({
  value,
  method,
}: {
  value: DecimalString | null;
  method?: string | null;
}) {
  const band = confidenceBand(value);
  return (
    <span
      className={cn(
        "num inline-flex h-[18px] items-center gap-1 rounded-sm border px-1.5 text-[10.5px] whitespace-nowrap",
        band === "high" && "border-line-strong bg-elevated text-zinc-200",
        band === "medium" && "border-line bg-raised text-zinc-400",
        (band === "low" || band === "none") && "border-dashed border-line-strong text-zinc-500",
      )}
      title={`Match confidence ${formatConfidence(value)}${method ? ` via ${method}` : ""}`}
    >
      {method && <span className="text-zinc-500">{method}</span>}
      {formatConfidence(value)}
    </span>
  );
}
