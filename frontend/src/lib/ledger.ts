/**
 * Joins a report's line items, verdicts and findings into ledger rows. Pure presentation:
 * every amount is the backend's own decimal string; nothing is recomputed here.
 */

import { compareDecimal } from "@/lib/format";
import type {
  AuditReportResponse,
  DecimalString,
  LineAuditVerdict,
  ResolvedLineItem,
  RuleFindingOut,
  VerdictStatus,
} from "@/types/forensics";

export interface LedgerRow {
  /** Stable key: `p{page}-l{line}` (line numbers are unique per page). */
  id: string;
  lineNumber: number;
  pageNumber: number;
  item: ResolvedLineItem;
  verdict: LineAuditVerdict | null;
  status: VerdictStatus;
  findings: RuleFindingOut[];
  /** The verdict's overcharge delta ("0.00" when there is no verdict). */
  overcharge: DecimalString;
  /** Ceiling for the billed unit: pack-scaled when the resolver scaled it. */
  ceiling: DecimalString | null;
  /** Billed unit rate strictly above the ceiling. */
  rateAboveCeiling: boolean;
}

export type Selection = { kind: "row"; id: string } | { kind: "finding"; index: number };

export function rowId(pageNumber: number, lineNumber: number): string {
  return `p${pageNumber}-l${lineNumber}`;
}

function fallbackStatus(item: ResolvedLineItem): VerdictStatus {
  return item.reference ? "VERIFIED" : "UNMATCHED";
}

export function buildLedgerRows(report: AuditReportResponse | null): LedgerRow[] {
  if (!report) return [];
  const verdicts = new Map<string, LineAuditVerdict>();
  for (const verdict of report.line_verdicts) {
    verdicts.set(rowId(verdict.page_number, verdict.line_number), verdict);
  }
  const findingsByRow = new Map<string, RuleFindingOut[]>();
  for (const finding of report.findings) {
    if (finding.line_number == null) continue;
    const key = rowId(finding.page_number ?? 1, finding.line_number);
    const bucket = findingsByRow.get(key);
    if (bucket) bucket.push(finding);
    else findingsByRow.set(key, [finding]);
  }

  return report.line_items
    .map((item): LedgerRow => {
      const id = rowId(item.page_number, item.line_number);
      const verdict = verdicts.get(id) ?? null;
      const ceiling = item.effective_ceiling_price ?? item.reference?.ceiling_price ?? null;
      return {
        id,
        lineNumber: item.line_number,
        pageNumber: item.page_number,
        item,
        verdict,
        status: verdict?.status ?? fallbackStatus(item),
        findings: findingsByRow.get(id) ?? [],
        overcharge: verdict?.overcharge_delta ?? "0.00",
        ceiling,
        rateAboveCeiling: ceiling != null && compareDecimal(item.unit_price, ceiling) > 0,
      };
    })
    .sort((a, b) => a.pageNumber - b.pageNumber || a.lineNumber - b.lineNumber);
}

/** Findings not tied to one line (e.g. GRAND_TOTAL_MISMATCH). */
export function documentLevelFindings(report: AuditReportResponse | null): RuleFindingOut[] {
  return report ? report.findings.filter((finding) => finding.line_number == null) : [];
}
