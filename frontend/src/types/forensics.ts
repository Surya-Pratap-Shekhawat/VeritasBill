/**
 * Wire types for the Veritas Bill API. They mirror the Pydantic v2 contracts in
 * `backend/app/schemas/contracts.py` field for field.
 *
 * Every money, quantity, rate and confidence value arrives as a JSON *string*
 * (`"11430.60"`, `"10.000"`, `"12.00"`, `"0.9876"`): Pydantic serialises `Decimal` that
 * way. They stay strings here and are only ever formatted or compared exactly
 * (see `lib/format.ts`). Never `Number()` / `parseFloat()` them.
 */

/** A base-10 decimal serialised by the backend, e.g. `"300.00"`. Never coerce to `number`. */
export type DecimalString = string;
/** RFC 4122 UUID string. */
export type UUID = string;
/** ISO-8601 timestamp, e.g. `"2026-12-15T13:30:20.465282Z"`. */
export type ISODateTime = string;
/** ISO-8601 calendar date, e.g. `"2026-12-15"`. */
export type ISODate = string;

export type JobStatus = "QUEUED" | "PROCESSING" | "COMPLETED" | "FAILED";

/** `audit_jobs.current_stage` values written by the worker. */
export type PipelineStage =
  | "UPLOADED"
  | "QUEUED"
  | "OCR_EXTRACTION"
  | "STRUCTURED_PARSING"
  | "ENTITY_RESOLUTION"
  | "FORENSIC_AUDIT"
  | "COMPLETED"
  | "FAILED";

export type Severity = "CRITICAL" | "WARNING" | "INFO";

export type VerdictStatus = "CRITICAL" | "WARNING" | "VERIFIED" | "UNMATCHED";

export type MatchMethod =
  | "EXACT_SKU"
  | "ALIAS"
  | "TRIGRAM"
  | "VECTOR"
  | "LLM_ASSISTED"
  | "MANUAL"
  | "UNMATCHED";

export type ItemCategory =
  | "PHARMACY"
  | "DIAGNOSTIC"
  | "CONSUMABLE"
  | "PROCEDURE"
  | "AUTO_LABOR"
  | "AUTO_PART";

export type UnitOfMeasure = "TAB" | "STRIP" | "VIAL" | "TEST" | "DAY" | "HOUR" | "UNIT";

/** Rule codes emitted by the deterministic engine (`app/forensics/rules.py`). */
export type ActiveRuleCode =
  | "ARITHMETIC_MISMATCH"
  | "PRICE_CEILING_EXCEEDED"
  | "TAX_SLAB_VIOLATION"
  | "UNBUNDLED_CONSUMABLE"
  | "DUPLICATE_CHARGE"
  | "DURATION_ANOMALY"
  | "GRAND_TOTAL_MISMATCH";

/** Step-1 codes still accepted by the `RuleCode` enum (older rows may carry them). */
export type LegacyRuleCode =
  | "PRICE_ABOVE_CEILING"
  | "TAX_RATE_MISMATCH"
  | "TAX_AMOUNT_MISMATCH"
  | "LINE_ARITHMETIC_MISMATCH";

export type RuleCode = ActiveRuleCode | LegacyRuleCode;

/** Page box normalised to [0, 1]; origin top-left. The only floats in the API. */
export interface BoundingBox {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface ReferenceItemOut {
  id: UUID;
  sku_code: string;
  canonical_name: string;
  aliases: string[];
  category: ItemCategory;
  unit_of_measure: UnitOfMeasure;
  ceiling_price: DecimalString;
  expected_tax_rate: DecimalString;
  regulatory_source: string;
  is_bundled_item: boolean;
}

export interface ResolvedLineItem {
  id: UUID | null;
  job_id: UUID | null;
  line_number: number;
  page_number: number;
  raw_description: string;
  /** Numeric(10,3), e.g. `"10.000"`. */
  quantity: DecimalString;
  unit_price: DecimalString;
  /** Percent, e.g. `"12.00"`; null when the bill prints no rate. */
  tax_rate_applied: DecimalString | null;
  tax_amount: DecimalString;
  line_total: DecimalString;
  bbox: BoundingBox | null;
  matched_reference_id: UUID | null;
  /** Numeric(5,4) in [0, 1], e.g. `"0.9876"`. */
  match_confidence: DecimalString | null;
  match_method: MatchMethod | null;
  reference: ReferenceItemOut | null;
  unit_of_measure: string | null;
  /** Reference ceiling scaled to the billed pack (e.g. strip of 10 = 10 × per-TAB ceiling). */
  effective_ceiling_price: DecimalString | null;
}

export interface RuleFindingOut {
  id: UUID | null;
  job_id: UUID | null;
  line_item_id: UUID | null;
  rule_code: RuleCode;
  severity: Severity;
  /** Both null for document-level findings (e.g. GRAND_TOTAL_MISMATCH). */
  line_number: number | null;
  page_number: number | null;
  billed_amount: DecimalString;
  fair_amount: DecimalString;
  /** billed_amount − fair_amount. */
  overcharge_delta: DecimalString;
  explanation: string;
  citation: string | null;
  created_at: ISODateTime | null;
}

export interface LineAuditVerdict {
  line_number: number;
  page_number: number;
  status: VerdictStatus;
  billed_line_total: DecimalString;
  fair_line_total: DecimalString;
  /** billed_line_total − fair_line_total, never negative. */
  overcharge_delta: DecimalString;
  rule_codes: string[];
}

export interface AuditSummary {
  total_line_items: number;
  matched_line_items: number;
  unmatched_line_items: number;
  critical_findings: number;
  warning_findings: number;
  info_findings: number;
}

export interface AuditReportResponse {
  job_id: UUID;
  status: JobStatus;
  current_stage: PipelineStage | string;
  filename: string;
  file_sha256: string;
  currency: string;
  vendor_name: string | null;
  invoice_number: string | null;
  invoice_date: ISODate | null;
  admission_days: number | null;
  error_message: string | null;
  stated_grand_total: DecimalString | null;
  total_billed: DecimalString | null;
  total_verified_fair: DecimalString | null;
  total_overcharge: DecimalString | null;
  line_items: ResolvedLineItem[];
  findings: RuleFindingOut[];
  line_verdicts: LineAuditVerdict[];
  total_pages: number | null;
  file_mime_type: string | null;
  created_at: ISODateTime | null;
  updated_at: ISODateTime | null;
  summary: AuditSummary;
}

export interface JobSummary {
  job_id: UUID;
  filename: string;
  status: JobStatus;
  current_stage: PipelineStage | string;
  currency: string;
  vendor_name: string | null;
  invoice_number: string | null;
  admission_days: number | null;
  error_message: string | null;
  total_billed: DecimalString | null;
  total_overcharge: DecimalString | null;
  created_at: ISODateTime | null;
  updated_at: ISODateTime | null;
}

/** POST /api/v1/jobs/upload — 202 when queued, 200 with `cached: true` when reused. */
export interface JobUploadResponse {
  job_id: UUID;
  status: JobStatus;
  cached: boolean;
  file_sha256: string;
  filename: string;
}

/** One SSE `data:` frame from GET /api/v1/jobs/{id}/events. */
export interface JobProgressEvent {
  job_id: UUID;
  status: JobStatus;
  current_stage: PipelineStage | string;
  progress_pct: number;
  message: string | null;
  error_message: string | null;
  emitted_at: ISODateTime;
}

/** GET /api/v1/health. */
export interface HealthResponse {
  status: "ok" | "degraded";
  version: string;
  database: boolean;
  redis: boolean;
  /** `"deterministic"`, or `"claude:<model>"` when ANTHROPIC_API_KEY is set. */
  extraction_mode: string;
}

export interface UploadOptions {
  /** 1–365; omit to use the stay printed on the bill. */
  admissionDays?: number | null;
  /** ISO 4217 code, e.g. "INR". */
  currency?: string;
  /** Re-run the audit even when an identical upload exists. */
  force?: boolean;
}

// ---------------------------------------------------------------------------------------
// Step 6: live samples, dispute notice, rate schedules and match tester
// ---------------------------------------------------------------------------------------

/** POST /api/v1/jobs/samples/{preset}. */
export type SamplePreset = "hospital" | "diagnostic" | "auto";

/** GET /api/v1/jobs/{id}/dispute-letter. */
export interface DisputeLetterResponse {
  job_id: UUID;
  subject: string;
  letter_markdown: string;
  total_disputed: DecimalString;
  currency: string;
  citations: string[];
  /** `"claude"` only when the prose polish was requested, available and number-preserving. */
  summary_source: "deterministic" | "claude";
}

/** GET /api/v1/reference/items query. */
export interface ReferenceItemQuery {
  q?: string;
  category?: ItemCategory | null;
  /** 1–500, default 100. */
  limit?: number;
}

/** POST /api/v1/reference/test-match body. */
export interface ReferenceMatchRequest {
  raw_description: string;
  category_hint?: ItemCategory | null;
}

/** One Tier-2 candidate as scored by the hybrid resolver. */
export interface ResolverCandidateOut {
  rank: number;
  sku_code: string;
  canonical_name: string;
  category: ItemCategory;
  unit_of_measure: UnitOfMeasure;
  lexical_rank: number | null;
  vector_rank: number | null;
  lexical_similarity: DecimalString | null;
  vector_similarity: DecimalString | null;
  rrf_score: DecimalString;
  fused_score: DecimalString;
  evidence: DecimalString;
  dosage_conflict: boolean;
  category_boosted: boolean;
}

/** POST /api/v1/reference/test-match response. */
export interface ReferenceMatchResponse {
  raw_description: string;
  cleaned_query: string;
  expanded_query: string;
  dosage_tokens: string[];
  pack_multiplier: number;
  match: ResolvedLineItem;
  /** Numeric(5,4), e.g. `"0.5500"`. */
  confidence_threshold: DecimalString;
  candidates: ResolverCandidateOut[];
}

export const ITEM_CATEGORIES: readonly ItemCategory[] = [
  "PHARMACY",
  "DIAGNOSTIC",
  "CONSUMABLE",
  "PROCEDURE",
  "AUTO_LABOR",
  "AUTO_PART",
];

export const TERMINAL_STATUSES: ReadonlySet<JobStatus> = new Set<JobStatus>(["COMPLETED", "FAILED"]);

export function isTerminal(status: JobStatus): boolean {
  return TERMINAL_STATUSES.has(status);
}
