"use client";

import { ChevronDown, ChevronUp, FileSearch, Scale, X } from "lucide-react";
import type { ReactNode } from "react";

import { ConfidenceBadge, SeverityPill, VerdictPill } from "@/components/Badges";
import {
  confidenceMeter,
  formatConfidence,
  formatMoney,
  formatPercent,
  formatQuantity,
  humanizeCode,
  isPositive,
  padLine,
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
  /** Fill the available height (mobile "Proof" tab) instead of the fixed bottom panel. */
  fill?: boolean;
}

function Section({ title, children, className }: { title: string; children: ReactNode; className?: string }) {
  return (
    <section className={cn("min-w-0", className)}>
      <h3 className="mb-2 text-[10.5px] font-medium tracking-[0.12em] text-zinc-500 uppercase">{title}</h3>
      {children}
    </section>
  );
}

function Field({ label, children, mono = false }: { label: string; children: ReactNode; mono?: boolean }) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-line/60 py-1 text-[12px] last:border-b-0">
      <span className="shrink-0 text-zinc-500">{label}</span>
      <span className={cn("min-w-0 truncate text-right text-zinc-200", mono && "num")}>{children}</span>
    </div>
  );
}

/** Billed − fair = delta, exactly as the deterministic engine reported it. */
function MathProof({
  billed,
  fair,
  delta,
  currency,
  billedLabel = "Billed",
  fairLabel = "Verified fair value",
}: {
  billed: string;
  fair: string;
  delta: string;
  currency: string;
  billedLabel?: string;
  fairLabel?: string;
}) {
  const over = isPositive(delta);
  return (
    <div className="num rounded border border-line bg-canvas text-[12px]">
      <div className="flex justify-between px-2.5 py-1.5">
        <span className="font-sans text-zinc-500">{billedLabel}</span>
        <span className="text-zinc-100">{formatMoney(billed, currency)}</span>
      </div>
      <div className="flex justify-between px-2.5 py-1.5">
        <span className="font-sans text-zinc-500">− {fairLabel}</span>
        <span className="text-zinc-300">{formatMoney(fair, currency)}</span>
      </div>
      <div
        className={cn(
          "flex justify-between border-t border-line px-2.5 py-1.5",
          over ? "bg-critical/[0.06] text-critical" : "text-verified",
        )}
      >
        <span className="font-sans">= {over ? "Overcharge" : "No excess"}</span>
        <span className="font-medium">{formatMoney(delta, currency, { signed: over })}</span>
      </div>
    </div>
  );
}

function FindingCard({ finding, currency }: { finding: RuleFindingOut; currency: string }) {
  return (
    <li className="rounded border border-line bg-raised">
      <div className="flex flex-wrap items-center gap-2 border-b border-line px-2.5 py-1.5">
        <SeverityPill severity={finding.severity} />
        <span className="num text-[11.5px] text-zinc-200">{finding.rule_code}</span>
        <span className="text-[11.5px] text-zinc-500">{humanizeCode(finding.rule_code)}</span>
        <span className="num ml-auto text-[11.5px]">
          <span className="text-zinc-500">{formatMoney(finding.billed_amount, currency)}</span>
          <span className="px-1 text-zinc-600">→</span>
          <span className="text-zinc-300">{formatMoney(finding.fair_amount, currency)}</span>
          <span className={cn("pl-2", isPositive(finding.overcharge_delta) ? "text-critical" : "text-zinc-500")}>
            {formatMoney(finding.overcharge_delta, currency, { signed: true })}
          </span>
        </span>
      </div>
      <p className="px-2.5 py-2 text-[12px] leading-relaxed text-zinc-300">{finding.explanation}</p>
      {finding.citation && (
        <div className="flex items-center gap-1.5 border-t border-line px-2.5 py-1.5 text-[11px] text-zinc-500">
          <Scale size={11} className="shrink-0" />
          <span className="num truncate" title={finding.citation}>
            {finding.citation}
          </span>
        </div>
      )}
    </li>
  );
}

function RowProof({ row, currency }: { row: LedgerRow; currency: string }) {
  const { item, verdict } = row;
  const reference = item.reference;
  const box = item.bbox;
  return (
    <div className="grid gap-4 p-3 xl:grid-cols-3">
      <Section title="Extraction · raw OCR">
        <blockquote className="num mb-2 rounded border border-line bg-canvas px-2.5 py-2 text-[12px] break-words text-zinc-100">
          “{item.raw_description}”
        </blockquote>
        <Field label="Quantity" mono>
          {formatQuantity(item.quantity)}
          {item.unit_of_measure && <span className="pl-1 text-zinc-500">{item.unit_of_measure}</span>}
        </Field>
        <Field label="Billed unit rate" mono>
          {formatMoney(item.unit_price, currency)}
        </Field>
        <Field label="Tax" mono>
          {item.tax_rate_applied != null ? formatPercent(item.tax_rate_applied) : "—"}
          <span className="pl-1.5 text-zinc-500">{formatMoney(item.tax_amount, currency)}</span>
        </Field>
        <Field label="Printed line total" mono>
          {formatMoney(item.line_total, currency)}
        </Field>
        <Field label="Position" mono>
          P{item.page_number} · L{padLine(item.line_number)}
        </Field>
        <Field label="Bounding box" mono>
          {box ? `${box.x1.toFixed(3)}, ${box.y1.toFixed(3)} → ${box.x2.toFixed(3)}, ${box.y2.toFixed(3)}` : "not located"}
        </Field>
      </Section>

      <Section title="Resolution · regulation">
        {reference ? (
          <>
            <div className="mb-2 rounded border border-line bg-canvas px-2.5 py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="num text-[12px] text-zinc-100">{reference.sku_code}</span>
                <ConfidenceBadge value={item.match_confidence} method={item.match_method} />
              </div>
              <div className="mt-1 text-[12px] text-zinc-300">{reference.canonical_name}</div>
              <div className="mt-2 h-1 overflow-hidden rounded-full bg-line" title={`Confidence ${formatConfidence(item.match_confidence)}`}>
                <div className="h-full bg-zinc-300" style={{ width: `${confidenceMeter(item.match_confidence)}%` }} />
              </div>
            </div>
            <Field label="Category">{humanizeCode(reference.category)}</Field>
            <Field label="Regulatory source" mono>
              {reference.regulatory_source}
            </Field>
            <Field label={`Ceiling / ${reference.unit_of_measure}`} mono>
              {formatMoney(reference.ceiling_price, currency)}
            </Field>
            <Field label="Ceiling for billed unit" mono>
              <span className={cn(row.rateAboveCeiling && "text-critical")}>
                {formatMoney(row.ceiling, currency)}
              </span>
            </Field>
            <Field label="Expected tax slab" mono>
              {formatPercent(reference.expected_tax_rate)}
            </Field>
            <Field label="Bundled item">{reference.is_bundled_item ? "Yes — billable only inside a package" : "No"}</Field>
          </>
        ) : (
          <div className="rounded border border-dashed border-line-strong px-2.5 py-3 text-[12px] leading-relaxed text-zinc-400">
            No catalogue item cleared the resolver&apos;s confidence floor
            {item.match_confidence ? (
              <>
                {" "}
                (best <span className="num">{formatConfidence(item.match_confidence)}</span>)
              </>
            ) : null}
            . Ceiling and tax-slab rules need a reference, so they cannot run; unless an arithmetic or duplicate rule fires, the line is carried at its billed value.
          </div>
        )}
      </Section>

      <Section title="Deterministic proof">
        {verdict ? (
          <MathProof
            billed={verdict.billed_line_total}
            fair={verdict.fair_line_total}
            delta={verdict.overcharge_delta}
            currency={currency}
            billedLabel="Billed line total"
          />
        ) : (
          <div className="text-[12px] text-zinc-500">No verdict recorded for this line.</div>
        )}
        {verdict && verdict.rule_codes.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1">
            {verdict.rule_codes.map((code) => (
              <span key={code} className="num rounded-sm border border-line px-1.5 text-[10.5px] text-zinc-400">
                {code}
              </span>
            ))}
          </div>
        )}
      </Section>

      <Section title={`Rule findings · ${row.findings.length}`} className="xl:col-span-3">
        {row.findings.length > 0 ? (
          <ul className="space-y-2">
            {row.findings.map((finding, index) => (
              <FindingCard key={finding.id ?? `${finding.rule_code}-${index}`} finding={finding} currency={currency} />
            ))}
          </ul>
        ) : (
          <div className="rounded border border-line px-2.5 py-2 text-[12px] text-zinc-500">
            {row.status === "VERIFIED"
              ? "No rule fired: arithmetic, ceiling, tax-slab, unbundling, duplicate and duration checks all reconcile, so fair value equals the billed total."
              : "No rule fired for this line."}
          </div>
        )}
      </Section>
    </div>
  );
}

function FindingProof({ finding, currency }: { finding: RuleFindingOut; currency: string }) {
  return (
    <div className="grid gap-4 p-3 xl:grid-cols-3">
      <Section title="Document-level finding" className="xl:col-span-2">
        <ul>
          <FindingCard finding={finding} currency={currency} />
        </ul>
      </Section>
      <Section title="Deterministic proof">
        <MathProof
          billed={finding.billed_amount}
          fair={finding.fair_amount}
          delta={finding.overcharge_delta}
          currency={currency}
          billedLabel="Billed amount"
          fairLabel="Fair amount"
        />
      </Section>
    </div>
  );
}

export function LineForensicDrawer({ subject, currency, open, onToggleOpen, onClear, fill = false }: LineForensicDrawerProps) {
  const title =
    subject?.kind === "row"
      ? `Line ${padLine(subject.row.lineNumber)} · Page ${subject.row.pageNumber}`
      : subject?.kind === "finding"
        ? humanizeCode(subject.finding.rule_code)
        : "No selection";

  return (
    <section
      className={cn(
        "flex min-h-0 shrink-0 flex-col border-t border-line bg-panel",
        fill ? "h-full flex-1 border-t-0" : open ? "h-[clamp(220px,38%,360px)]" : "h-9",
      )}
      aria-label="Forensic proof"
    >
      <header className="flex h-9 shrink-0 items-center gap-2 border-b border-line px-3">
        <FileSearch size={13} className="text-zinc-500" />
        <span className="text-[10.5px] font-medium tracking-[0.12em] text-zinc-500">FORENSIC PROOF</span>
        <span className="h-3.5 w-px bg-line" />
        <span className="num truncate text-[12px] text-zinc-200">{title}</span>
        {subject?.kind === "row" && <VerdictPill status={subject.row.status} />}
        {subject?.kind === "finding" && <SeverityPill severity={subject.finding.severity} />}
        <div className="ml-auto flex items-center gap-0.5">
          {subject && (
            <button
              type="button"
              onClick={onClear}
              className="rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200"
              aria-label="Clear selection"
              title="Clear selection (Esc)"
            >
              <X size={13} />
            </button>
          )}
          {!fill && (
            <button
              type="button"
              onClick={onToggleOpen}
              className="rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200"
              aria-label={open ? "Collapse proof panel" : "Expand proof panel"}
              aria-expanded={open}
            >
              {open ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
            </button>
          )}
        </div>
      </header>
      {(open || fill) && (
        <div className="min-h-0 flex-1 overflow-y-auto">
          {subject?.kind === "row" && <RowProof row={subject.row} currency={currency} />}
          {subject?.kind === "finding" && <FindingProof finding={subject.finding} currency={currency} />}
          {!subject && (
            <div className="flex h-full min-h-24 items-center justify-center px-6 text-center text-[12px] text-zinc-600">
              Select a ledger row or a bounding box to inspect its deterministic proof.
            </div>
          )}
        </div>
      )}
    </section>
  );
}
