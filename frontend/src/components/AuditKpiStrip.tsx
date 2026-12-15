import { FileWarning } from "lucide-react";
import type { ReactNode } from "react";

import { formatMoney, isPositive } from "@/lib/format";
import type { LedgerRow } from "@/lib/ledger";
import { cn } from "@/lib/utils";
import type { AuditReportResponse } from "@/types/forensics";

interface AuditKpiStripProps {
  report: AuditReportResponse;
  rows: LedgerRow[];
  /** Opens the dispute dossier; the button shows only when this is given. */
  onGenerateDossier?: () => void;
}

function Cell({
  label,
  caption,
  children,
  sub,
  accent,
}: {
  label: string;
  /** One-line plain-English meaning of the figure, for first-time readers. */
  caption: string;
  children: ReactNode;
  sub: ReactNode;
  accent?: "critical" | "verified";
}) {
  return (
    <div
      className={cn(
        "relative flex min-w-0 flex-col justify-center gap-1 bg-panel px-4 py-2.5",
      )}
    >
      {accent === "critical" && <span className="pointer-events-none absolute inset-0 bg-critical/[0.04]" />}
      {accent && (
        <span
          className={cn(
            "absolute inset-y-0 left-0 w-0.5",
            accent === "critical" ? "bg-critical" : "bg-verified",
          )}
        />
      )}
      <span className="text-[10.5px] font-medium tracking-[0.12em] text-zinc-500 uppercase">{label}</span>
      <div className="min-w-0 truncate">{children}</div>
      <div className="-mt-0.5 min-w-0 truncate text-[10.5px] text-zinc-600" title={caption}>
        {caption}
      </div>
      <div className="min-w-0 truncate text-[11px] text-zinc-500">{sub}</div>
    </div>
  );
}

export function AuditKpiStrip({ report, rows, onGenerateDossier }: AuditKpiStripProps) {
  const { summary, currency } = report;
  const overcharged = isPositive(report.total_overcharge);
  const flaggedLines = rows.filter((row) => isPositive(row.overcharge)).length;
  const totalMismatch = report.findings.some((finding) => finding.rule_code === "GRAND_TOTAL_MISMATCH");
  const findingCount = report.findings.length;
  const disputable = report.status === "COMPLETED" && (findingCount > 0 || overcharged);

  return (
    <div
      className={cn(
        "grid shrink-0 grid-cols-2 gap-px border-b border-line bg-line",
        onGenerateDossier ? "lg:grid-cols-[1fr_1fr_1fr_1fr_auto]" : "lg:grid-cols-4",
      )}
    >
      <Cell
        label="Total Billed"
        caption="Sum of all invoice charges"
        sub={
          report.stated_grand_total ? (
            <span className={cn(totalMismatch && "text-warning")}>
              Stated <span className="num">{formatMoney(report.stated_grand_total, currency)}</span>
              {totalMismatch && " · mismatch"}
            </span>
          ) : (
            <>
              <span className="num">{summary.total_line_items}</span> line items · no stated total
            </>
          )
        }
      >
        <span className="num text-[19px] leading-tight text-zinc-50">
          {formatMoney(report.total_billed, currency)}
        </span>
      </Cell>

      <Cell
        label="Verified Fair Value"
        caption="Legally compliant baseline"
        sub={
          <>
            <span className="num">{summary.matched_line_items}</span>
            <span className="text-zinc-600">/</span>
            <span className="num">{summary.total_line_items}</span> lines matched to catalogue
          </>
        }
      >
        <span className="num text-[19px] leading-tight text-zinc-50">
          {formatMoney(report.total_verified_fair, currency)}
        </span>
      </Cell>

      <Cell
        label="Recoverable Overcharge"
        caption="Disputable excess charges"
        accent={overcharged ? "critical" : "verified"}
        sub={
          overcharged ? (
            <>
              <span className="num">{flaggedLines}</span> line{flaggedLines === 1 ? "" : "s"} above fair value
            </>
          ) : (
            <span className="text-verified">No overcharge detected</span>
          )
        }
      >
        <span
          className={cn(
            "num text-[19px] leading-tight",
            overcharged ? "font-medium text-critical" : "text-verified",
          )}
        >
          {formatMoney(report.total_overcharge, currency)}
        </span>
      </Cell>

      <Cell
        label="Audit Findings"
        caption="Rule violations triggered"
        sub={
          <span className="flex items-center gap-2.5">
            <span className="flex items-center gap-1">
              <span className="size-1.5 rounded-full bg-critical" />
              <span className="num">{summary.critical_findings}</span> critical
            </span>
            <span className="flex items-center gap-1">
              <span className="size-1.5 rounded-full bg-warning" />
              <span className="num">{summary.warning_findings}</span> warn
            </span>
            <span className="flex items-center gap-1">
              <span className="size-1.5 rounded-full bg-unmatched" />
              <span className="num">{summary.unmatched_line_items}</span> unmatched
            </span>
          </span>
        }
      >
        <span className="num text-[19px] leading-tight text-zinc-50">
          {findingCount}
          <span className="ml-1.5 font-sans text-[12px] text-zinc-500">
            rule finding{findingCount === 1 ? "" : "s"}
            {summary.info_findings > 0 && ` · ${summary.info_findings} info`}
          </span>
        </span>
      </Cell>

      {onGenerateDossier && (
        <div className="col-span-2 flex items-center bg-panel px-3 py-2 lg:col-span-1">
          <button
            type="button"
            onClick={onGenerateDossier}
            disabled={!disputable}
            title={
              disputable
                ? "Build a regulatory-cited dispute notice from this audit"
                : "Nothing to dispute: no findings and no overcharge"
            }
            className="inset-hairline flex h-8 w-full items-center justify-center gap-2 rounded border border-line-strong bg-surface px-3 text-[12px] font-medium whitespace-nowrap text-zinc-100 hover:bg-active disabled:cursor-not-allowed disabled:border-line disabled:bg-panel disabled:text-zinc-600"
          >
            <FileWarning size={14} className={disputable ? "text-critical" : undefined} />
            Generate Dispute Dossier
          </button>
        </div>
      )}
    </div>
  );
}
