import { ExternalLink, FileText } from "lucide-react";
import { useMemo, type ReactNode } from "react";

import { getOriginalFileUrl } from "@/lib/api";
import {
  basisPoints,
  compareDecimal,
  formatBasisPoints,
  formatMoney,
  isPositive,
  subtractMoney,
  sumMoney,
} from "@/lib/format";
import type { LedgerRow } from "@/lib/ledger";
import { cn } from "@/lib/utils";
import type { AuditReportResponse, DecimalString } from "@/types/forensics";

interface AuditKpiStripProps {
  report: AuditReportResponse;
  rows: LedgerRow[];
  onOpenDispute: () => void;
}

function Cell({ label, caption, children }: { label: string; caption: ReactNode; children: ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5 bg-raised px-4 py-3">
      <span className="text-[11px] text-fg-2">{label}</span>
      <div className="min-w-0">{children}</div>
      <div className="truncate text-[11px] text-fg-3">{caption}</div>
    </div>
  );
}

interface Segment {
  key: "fair" | "critical" | "warning";
  label: string;
  amount: DecimalString;
  bp: number;
  color: string;
}

/**
 * The billed total split into fair, critical and warning shares.
 * total_billed = total_verified_fair + total_overcharge (engine invariant). The overcharge is
 * split by each line's worst finding: lines whose verdict is WARNING (tax slab, unbundling)
 * form the warning share; everything else, including document-level padding, is critical.
 */
function useComposition(report: AuditReportResponse, rows: LedgerRow[]): Segment[] {
  return useMemo(() => {
    const totalOvercharge = report.total_overcharge ?? "0.00";
    const fair = report.total_verified_fair ?? "0.00";
    const warningRaw = sumMoney(rows.filter((row) => row.status === "WARNING").map((row) => row.overcharge));
    const warning = compareDecimal(warningRaw, totalOvercharge) > 0 ? totalOvercharge : warningRaw;
    const criticalRaw = subtractMoney(totalOvercharge, warning);
    const critical = isPositive(criticalRaw) ? criticalRaw : "0.00";
    const base = sumMoney([fair, critical, warning]);
    const criticalBp = basisPoints(critical, base);
    const warningBp = basisPoints(warning, base);
    // Fair takes the remainder so the three shares always add up to the whole bar.
    const fairBp = isPositive(base) ? Math.max(0, 10000 - criticalBp - warningBp) : 0;
    return [
      { key: "fair", label: "Fair", amount: fair, bp: fairBp, color: "bg-verified" },
      { key: "critical", label: "Overcharge", amount: critical, bp: criticalBp, color: "bg-critical" },
      { key: "warning", label: "Warnings", amount: warning, bp: warningBp, color: "bg-warning" },
    ];
  }, [report.total_overcharge, report.total_verified_fair, rows]);
}

export function AuditKpiStrip({ report, rows, onOpenDispute }: AuditKpiStripProps) {
  const { summary, currency } = report;
  const overcharged = isPositive(report.total_overcharge);
  const totalMismatch = report.findings.some((finding) => finding.rule_code === "GRAND_TOTAL_MISMATCH");
  const findingCount = report.findings.length;
  const disputable = findingCount > 0 || overcharged;
  const segments = useComposition(report, rows);
  const overchargeShare = basisPoints(report.total_overcharge ?? "0.00", report.total_billed ?? "0.00");
  const hasTotal = isPositive(report.total_billed);

  return (
    <div className="shrink-0 border-b border-line-subtle bg-raised">
      <div className="grid grid-cols-2 gap-px bg-white/[0.06] lg:grid-cols-[repeat(4,minmax(0,1fr))_auto]">
        <Cell
          label="Total Billed"
          caption={
            totalMismatch && report.stated_grand_total ? (
              <span className="text-warning">
                Bill states <span className="num">{formatMoney(report.stated_grand_total, currency)}</span>
              </span>
            ) : (
              "Sum of billed charges"
            )
          }
        >
          <span className="num text-[18px] leading-tight font-medium text-fg">
            {formatMoney(report.total_billed, currency)}
          </span>
        </Cell>

        <Cell label="Verified Fair" caption="Compliant rate baseline">
          <span className="num text-[18px] leading-tight font-medium text-fg">
            {formatMoney(report.total_verified_fair, currency)}
          </span>
        </Cell>

        <Cell
          label="Overcharge"
          caption={
            overcharged && hasTotal ? (
              <>
                <span className="num">{formatBasisPoints(overchargeShare)}</span> of total
              </>
            ) : (
              "No overcharge found"
            )
          }
        >
          <span
            className={cn("num text-[18px] leading-tight font-medium", overcharged ? "text-critical" : "text-verified")}
          >
            {formatMoney(report.total_overcharge, currency)}
          </span>
        </Cell>

        <Cell
          label="Findings"
          caption={
            summary.unmatched_line_items > 0 ? (
              <>
                <span className="num">{summary.unmatched_line_items}</span> line
                {summary.unmatched_line_items === 1 ? "" : "s"} not in schedule
              </>
            ) : (
              "Every line matched a schedule"
            )
          }
        >
          <span className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5">
            <span className="num text-[18px] leading-tight font-medium text-fg">{findingCount}</span>
            <span className="flex items-center gap-3 text-[11px] text-fg-2">
              <span className="flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-critical" />
                <span className="num">{summary.critical_findings}</span> critical
              </span>
              <span className="flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-warning" />
                <span className="num">{summary.warning_findings}</span> warning
              </span>
            </span>
          </span>
        </Cell>

        <div className="col-span-2 flex items-center justify-end gap-2 bg-raised px-4 py-3 lg:col-span-1">
          <a
            href={getOriginalFileUrl(report.job_id)}
            target="_blank"
            rel="noreferrer"
            className="flex size-8 items-center justify-center rounded border border-line text-fg-2 transition-colors hover:border-line-strong hover:bg-hover hover:text-fg"
            aria-label="Open original document"
            title="Open original document"
          >
            <ExternalLink size={14} />
          </a>
          <button
            type="button"
            onClick={onOpenDispute}
            disabled={!disputable}
            title={disputable ? "Draft a dispute notice citing each finding" : "Nothing to dispute: no findings and no overcharge"}
            className="flex h-8 items-center gap-1.5 rounded bg-cta px-3 text-[12.5px] font-medium whitespace-nowrap text-cta-fg transition-colors hover:bg-cta-hover disabled:cursor-not-allowed disabled:bg-white/[0.07] disabled:text-fg-3"
          >
            <FileText size={14} />
            Dispute Notice
          </button>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-t border-white/[0.05] px-4 py-2">
        <div
          className="flex h-1.5 max-w-[420px] min-w-[160px] flex-1 overflow-hidden rounded-sm bg-white/[0.06]"
          role="img"
          aria-label={segments.map((segment) => `${segment.label} ${formatBasisPoints(segment.bp)}`).join(", ")}
        >
          {segments
            .filter((segment) => segment.bp > 0)
            .map((segment) => (
              <span
                key={segment.key}
                className={cn("h-full", segment.color)}
                style={{ width: `${segment.bp / 100}%` }}
                title={`${segment.label}: ${formatMoney(segment.amount, currency)}`}
              />
            ))}
        </div>
        <ul className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-fg-2">
          {segments.map((segment) => (
            <li
              key={segment.key}
              className="flex items-center gap-1.5"
              title={`${segment.label}: ${formatMoney(segment.amount, currency)}`}
            >
              <span className={cn("size-1.5 rounded-full", segment.color)} />
              {segment.label}
              <span className="num">{hasTotal ? formatBasisPoints(segment.bp) : "—"}</span>
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}
