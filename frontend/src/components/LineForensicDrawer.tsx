"use client";

import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp, X } from "lucide-react";
import type { ReactNode } from "react";

import {
  confidenceMeter,
  formatConfidence,
  formatMoney,
  formatPercent,
  formatQuantity,
  isPositive,
  matchMethodLabel,
  padLine,
  ruleLabel,
  severityTone,
  sourceLabel,
  verdictTone,
} from "@/lib/format";
import type { LedgerRow } from "@/lib/ledger";
import { cn } from "@/lib/utils";
import type { RuleFindingOut } from "@/types/forensics";

export type DrawerSubject =
  | { kind: "row"; row: LedgerRow }
  | { kind: "finding"; finding: RuleFindingOut; index: number }
  | null;

interface LineForensicDrawerProps {
  subject: DrawerSubject;
  currency: string;
  open: boolean;
  onToggleOpen: () => void;
  onClear: () => void;
  /** Move to the previous / next line in the ledger's on-screen order. */
  onStep: (step: 1 | -1) => void;
}

function Column({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex min-w-0 flex-col gap-3 p-4">
      <h3 className="text-[11px] font-medium text-fg-2">{title}</h3>
      {children}
    </section>
  );
}

function Row({ label, children, emphasis }: { label: string; children: ReactNode; emphasis?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-1 text-[12px]">
      <span className="shrink-0 text-fg-3">{label}</span>
      <span className={cn("num min-w-0 text-right break-words text-fg", emphasis)}>{children}</span>
    </div>
  );
}

function ConfidenceBar({ value }: { value: string | null }) {
  const width = confidenceMeter(value);
  return (
    <div className="flex items-center gap-2.5">
      <div className="h-1 flex-1 overflow-hidden rounded-full bg-white/[0.08]">
        <div className="h-full rounded-full bg-verified" style={{ width: `${width}%` }} />
      </div>
      <span className="num w-12 text-right text-[12px] text-fg">{formatConfidence(value)}</span>
    </div>
  );
}

function FindingList({ findings, currency }: { findings: RuleFindingOut[]; currency: string }) {
  return (
    <ul className="flex flex-col gap-4">
      {findings.map((finding, index) => {
        const tone = severityTone(finding.severity);
        return (
          <li key={finding.id ?? `${finding.rule_code}-${index}`} className="flex flex-col gap-1">
            <div className="flex items-baseline justify-between gap-3">
              <span className="flex items-center gap-1.5 text-[13px] font-medium text-fg">
                <span className={cn("size-1.5 shrink-0 rounded-full", tone.dot)} />
                {ruleLabel(finding.rule_code)}
              </span>
              {isPositive(finding.overcharge_delta) && (
                <span className="num shrink-0 text-[12px] text-critical">
                  {formatMoney(finding.overcharge_delta, currency, { signed: true })}
                </span>
              )}
            </div>
            <p className="text-[12px] leading-relaxed text-fg-2">{finding.explanation}</p>
            {finding.citation && <p className="text-[11px] leading-snug break-words text-fg-3">{finding.citation}</p>}
          </li>
        );
      })}
    </ul>
  );
}

function RowProof({ row, currency }: { row: LedgerRow; currency: string }) {
  const { item, verdict } = row;
  const reference = item.reference;
  const delta = verdict?.overcharge_delta ?? "0.00";
  const over = isPositive(delta);
  return (
    <>
      <Column title="Extraction & Match">
        <div className="num rounded-md border border-line-subtle bg-recessed px-2.5 py-2 text-[12px] break-words text-fg">
          {item.raw_description}
        </div>
        {reference ? (
          <div className="flex flex-col gap-2">
            <div>
              <div className="text-[13px] leading-snug text-fg">{reference.canonical_name}</div>
              <div className="mt-0.5 flex flex-wrap items-center gap-x-2 text-[11px] text-fg-3">
                <span className="num">{reference.sku_code}</span>
                <span aria-hidden="true">·</span>
                <span title={item.match_method ?? undefined}>{matchMethodLabel(item.match_method)}</span>
              </div>
            </div>
            <ConfidenceBar value={item.match_confidence} />
          </div>
        ) : (
          <p className="text-[12px] leading-relaxed text-fg-2">
            Not in any rate schedule
            {item.match_confidence ? (
              <>
                {" "}
                (closest match <span className="num">{formatConfidence(item.match_confidence)}</span>)
              </>
            ) : null}
            , so ceiling and tax checks do not apply. The line is kept at its billed value unless an arithmetic or
            duplicate check fires.
          </p>
        )}
        <p className="text-[11px] text-fg-3">
          {item.bbox ? (
            <>
              Page <span className="num">{item.page_number}</span>, line <span className="num">{padLine(item.line_number)}</span>
            </>
          ) : (
            "No region on the page"
          )}
        </p>
      </Column>

      <Column title="Price & Tax Math">
        <div className="divide-y divide-white/[0.05]">
          <Row label="Quantity × rate">
            {formatQuantity(item.quantity)} × {formatMoney(item.unit_price, currency)}
          </Row>
          {reference && (
            <Row label={`Ceiling / ${(item.unit_of_measure ?? reference.unit_of_measure).toLowerCase()}`} emphasis={row.rateAboveCeiling ? "text-critical" : undefined}>
              {formatMoney(row.ceiling, currency)}
            </Row>
          )}
          <Row label="Tax billed">
            {item.tax_rate_applied != null ? (
              <>
                {formatPercent(item.tax_rate_applied)}
                <span className="text-fg-3"> · {formatMoney(item.tax_amount, currency)}</span>
              </>
            ) : (
              formatMoney(item.tax_amount, currency)
            )}
          </Row>
          {reference && <Row label="Scheduled tax">{formatPercent(reference.expected_tax_rate)}</Row>}
        </div>
        {verdict ? (
          <div className="divide-y divide-white/[0.05] border-t border-line-subtle pt-1">
            <Row label="Billed">{formatMoney(verdict.billed_line_total, currency)}</Row>
            <Row label="Fair value">{formatMoney(verdict.fair_line_total, currency)}</Row>
            <Row label="Overcharge" emphasis={over ? "text-critical font-medium" : "text-verified"}>
              {over ? formatMoney(delta, currency, { signed: true }) : formatMoney("0.00", currency)}
            </Row>
          </div>
        ) : (
          <p className="text-[12px] text-fg-3">No verdict recorded for this line.</p>
        )}
      </Column>

      <Column title="Findings & Authority">
        {row.findings.length > 0 ? (
          <FindingList findings={row.findings} currency={currency} />
        ) : (
          <div className="flex flex-col gap-1">
            <span className="flex items-center gap-1.5 text-[13px] font-medium text-fg">
              <span className={cn("size-1.5 rounded-full", verdictTone(row.status).dot)} />
              {row.status === "VERIFIED" ? "Charge is fair" : "No issues found"}
            </span>
            <p className="text-[12px] leading-relaxed text-fg-2">
              {row.status === "VERIFIED"
                ? "Price, tax, quantity and duplicate checks all reconcile, so the fair value equals the billed amount."
                : "No check fired for this line."}
            </p>
          </div>
        )}
        {reference && (
          <p className="text-[11px] text-fg-3">
            Rate authority: <span className="text-fg-2">{sourceLabel(reference.regulatory_source)}</span>
          </p>
        )}
      </Column>
    </>
  );
}

function FindingProof({ finding, currency }: { finding: RuleFindingOut; currency: string }) {
  const over = isPositive(finding.overcharge_delta);
  return (
    <>
      <Column title="Scope">
        <p className="text-[12px] leading-relaxed text-fg-2">
          This finding concerns the bill as a whole (for example its grand total), not a single line, so there is no
          region to highlight on the page.
        </p>
      </Column>
      <Column title="Price & Tax Math">
        <div className="divide-y divide-white/[0.05]">
          <Row label="Billed">{formatMoney(finding.billed_amount, currency)}</Row>
          <Row label="Fair amount">{formatMoney(finding.fair_amount, currency)}</Row>
          <Row label="Overcharge" emphasis={over ? "text-critical font-medium" : "text-verified"}>
            {formatMoney(finding.overcharge_delta, currency, { signed: over })}
          </Row>
        </div>
      </Column>
      <Column title="Findings & Authority">
        <FindingList findings={[finding]} currency={currency} />
      </Column>
    </>
  );
}

export function LineForensicDrawer({ subject, currency, open, onToggleOpen, onClear, onStep }: LineForensicDrawerProps) {
  const title = (() => {
    if (subject?.kind === "row") {
      const { row } = subject;
      const first = row.findings[0];
      return `Line #${padLine(row.lineNumber)} · ${first ? ruleLabel(first.rule_code) : verdictTone(row.status).label}`;
    }
    if (subject?.kind === "finding") return `Whole bill · ${ruleLabel(subject.finding.rule_code)}`;
    return "Line details";
  })();

  const iconButton =
    "flex size-6 items-center justify-center rounded text-fg-3 transition-colors hover:bg-hover hover:text-fg disabled:opacity-30 disabled:hover:bg-transparent";

  return (
    <section
      className={cn(
        "flex min-h-0 shrink-0 flex-col border-t border-white/[0.09] bg-surface",
        open ? "h-[clamp(220px,40%,360px)]" : "h-9",
      )}
      aria-label="Line details"
    >
      <header className="flex h-9 shrink-0 items-center justify-between gap-3 border-b border-white/[0.06] px-4">
        <span className="min-w-0 truncate text-[13px] font-medium text-fg">{title}</span>
        <div className="flex shrink-0 items-center gap-0.5">
          {subject?.kind === "row" && (
            <>
              <button type="button" onClick={() => onStep(-1)} className={iconButton} aria-label="Previous line" title="Previous line (↑)">
                <ChevronLeft size={14} />
              </button>
              <button type="button" onClick={() => onStep(1)} className={iconButton} aria-label="Next line" title="Next line (↓)">
                <ChevronRight size={14} />
              </button>
              <span className="mx-1 h-4 w-px bg-white/[0.08]" aria-hidden="true" />
            </>
          )}
          <button
            type="button"
            onClick={onToggleOpen}
            className={iconButton}
            aria-label={open ? "Collapse details" : "Expand details"}
            aria-expanded={open}
          >
            {open ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
          </button>
          {subject && (
            <button type="button" onClick={onClear} className={iconButton} aria-label="Close details" title="Close (Esc)">
              <X size={14} />
            </button>
          )}
        </div>
      </header>

      {open && (
        <div className="@container min-h-0 flex-1 overflow-y-auto">
          {subject ? (
            <div className="grid grid-cols-1 divide-y divide-white/[0.06] @[600px]:grid-cols-3 @[600px]:divide-x @[600px]:divide-y-0">
              {subject.kind === "row" ? (
                <RowProof row={subject.row} currency={currency} />
              ) : (
                <FindingProof finding={subject.finding} currency={currency} />
              )}
            </div>
          ) : (
            <div className="flex h-full min-h-24 items-center justify-center px-6 text-center text-[12px] text-fg-3">
              Select a line on the bill or in the ledger to see how it was checked.
            </div>
          )}
        </div>
      )}
    </section>
  );
}
