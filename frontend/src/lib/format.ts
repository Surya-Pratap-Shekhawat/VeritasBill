/**
 * Exact formatting for backend decimal strings.
 *
 * Money, quantities, rates and confidences arrive as decimal strings (`"11430.60"`).
 * They are parsed into scaled `BigInt`s here: no `Number()`, no `parseFloat()`, so no
 * binary-float rounding can ever creep into a displayed amount. Rounding, where a
 * display needs fewer places than the value carries, is ROUND_HALF_UP like the backend.
 */

import type { DecimalString, Severity, VerdictStatus } from "@/types/forensics";

const DECIMAL_RE = /^([+-])?(\d+)(?:\.(\d+))?$/;
const PLACEHOLDER = "—";

interface ParsedDecimal {
  negative: boolean;
  digits: string; // integer and fraction digits concatenated, no sign
  scale: number; // number of fraction digits in `digits`
}

function parseDecimal(value: string): ParsedDecimal | null {
  const match = DECIMAL_RE.exec(value.trim());
  if (!match) return null;
  const [, sign, whole = "0", fraction = ""] = match;
  return { negative: sign === "-", digits: `${whole}${fraction}`, scale: fraction.length };
}

/**
 * The value as an integer number of `10^-scale` units, rounded ROUND_HALF_UP
 * (ties away from zero). `toScaled("2.045", 2) === 205n`.
 */
export function toScaled(value: DecimalString, scale: number): bigint | null {
  const parsed = parseDecimal(value);
  if (!parsed) return null;
  let magnitude = BigInt(parsed.digits);
  if (parsed.scale <= scale) {
    magnitude *= 10n ** BigInt(scale - parsed.scale);
  } else {
    const divisor = 10n ** BigInt(parsed.scale - scale);
    const quotient = magnitude / divisor;
    const remainder = magnitude % divisor;
    magnitude = remainder * 2n >= divisor ? quotient + 1n : quotient;
  }
  return parsed.negative ? -magnitude : magnitude;
}

/** Exact comparison of two decimal strings: -1, 0 or 1. Unparseable values sort first. */
export function compareDecimal(a: DecimalString, b: DecimalString): -1 | 0 | 1 {
  const pa = parseDecimal(a);
  const pb = parseDecimal(b);
  if (!pa || !pb) return pa ? 1 : pb ? -1 : 0;
  const scale = Math.max(pa.scale, pb.scale);
  const va = toScaled(a, scale) ?? 0n;
  const vb = toScaled(b, scale) ?? 0n;
  return va < vb ? -1 : va > vb ? 1 : 0;
}

/** Null-aware comparison for table sorting: nulls always sort after values. */
export function compareNullableDecimal(
  a: DecimalString | null | undefined,
  b: DecimalString | null | undefined,
): number {
  if (a == null && b == null) return 0;
  if (a == null) return 1;
  if (b == null) return -1;
  return compareDecimal(a, b);
}

export function isPositive(value: DecimalString | null | undefined): boolean {
  if (value == null) return false;
  const scaled = toScaled(value, 2);
  return scaled !== null && scaled > 0n;
}

/** A scaled integer back to a plain decimal string: `fromScaled(-1205n, 2) === "-12.05"`. */
export function fromScaled(value: bigint, scale: number): DecimalString {
  const negative = value < 0n;
  const magnitude = negative ? -value : value;
  if (scale === 0) return `${negative ? "-" : ""}${magnitude}`;
  const base = 10n ** BigInt(scale);
  const fraction = (magnitude % base).toString().padStart(scale, "0");
  return `${negative ? "-" : ""}${magnitude / base}.${fraction}`;
}

/** Exact money sum (2 places, inputs rounded HALF_UP first, as the backend stores them). */
export function sumMoney(values: ReadonlyArray<DecimalString | null | undefined>): DecimalString {
  let total = 0n;
  for (const value of values) total += value == null ? 0n : (toScaled(value, 2) ?? 0n);
  return fromScaled(total, 2);
}

/** Exact `a − b` in money precision. */
export function subtractMoney(a: DecimalString, b: DecimalString): DecimalString {
  return fromScaled((toScaled(a, 2) ?? 0n) - (toScaled(b, 2) ?? 0n), 2);
}

/**
 * `part / whole` in basis points (0–10000), ROUND_HALF_UP, computed in BigInt.
 * The result is a layout quantity (bar widths, "61.07 %" labels), never money.
 */
export function basisPoints(part: DecimalString, whole: DecimalString): number {
  const p = toScaled(part, 2) ?? 0n;
  const w = toScaled(whole, 2) ?? 0n;
  if (w <= 0n || p <= 0n) return 0;
  const scaled = (p * 20000n + w) / (2n * w);
  return Number(scaled > 10000n ? 10000n : scaled);
}

/** Basis points as a one-decimal percentage, rounded half-up: `6107 -> "61.1%"`. */
export function formatBasisPoints(bp: number): string {
  const safe = Math.max(0, Math.min(10000, Math.round(bp)));
  const tenths = Math.floor((safe + 5) / 10);
  return `${Math.floor(tenths / 10)}.${tenths % 10}%`;
}

// ---------------------------------------------------------------------------------------
// Grouping
// ---------------------------------------------------------------------------------------

/** 1234567 -> "12,34,567" (Indian lakh/crore grouping). */
function groupIndian(integerDigits: string): string {
  if (integerDigits.length <= 3) return integerDigits;
  const last3 = integerDigits.slice(-3);
  let rest = integerDigits.slice(0, -3);
  const groups: string[] = [];
  while (rest.length > 2) {
    groups.unshift(rest.slice(-2));
    rest = rest.slice(0, -2);
  }
  if (rest) groups.unshift(rest);
  return `${groups.join(",")},${last3}`;
}

/** 1234567 -> "1,234,567". */
function groupWestern(integerDigits: string): string {
  return integerDigits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

const CURRENCY_SYMBOLS: Record<string, string> = {
  INR: "₹",
  USD: "$",
  EUR: "€",
  GBP: "£",
};

export function currencySymbol(currency: string): string {
  return CURRENCY_SYMBOLS[currency.toUpperCase()] ?? `${currency.toUpperCase()} `;
}

/** Split a scaled magnitude into grouped integer and zero-padded fraction parts. */
function splitScaled(magnitude: bigint, scale: number, indian: boolean): [string, string] {
  const base = 10n ** BigInt(scale);
  const whole = (magnitude / base).toString();
  const fraction = scale > 0 ? (magnitude % base).toString().padStart(scale, "0") : "";
  return [indian ? groupIndian(whole) : groupWestern(whole), fraction];
}

export interface MoneyFormatOptions {
  /** Prefix positive values with "+". */
  signed?: boolean;
  /** Omit the currency symbol (for dense columns with a currency header). */
  bare?: boolean;
}

/**
 * Format a money string exactly: `formatMoney("1250000.5", "INR") === "₹12,50,000.50"`,
 * `formatMoney("1250000.5", "USD") === "$1,250,000.50"`. Null renders as an em dash.
 */
export function formatMoney(
  value: DecimalString | null | undefined,
  currency = "INR",
  options: MoneyFormatOptions = {},
): string {
  if (value == null || value === "") return PLACEHOLDER;
  const scaled = toScaled(value, 2);
  if (scaled === null) return PLACEHOLDER; // "NaN", "Infinity", garbage
  const negative = scaled < 0n;
  const magnitude = negative ? -scaled : scaled;
  const code = (currency || "INR").toUpperCase();
  const [whole, fraction] = splitScaled(magnitude, 2, code === "INR");
  const sign = negative ? "−" : options.signed && magnitude > 0n ? "+" : "";
  const symbol = options.bare ? "" : currencySymbol(code);
  return `${sign}${symbol}${whole}.${fraction}`;
}

/** Money rounded HALF_UP to whole units: `formatMoneyWhole("11845.20", "INR") === "₹11,845"`. */
export function formatMoneyWhole(value: DecimalString | null | undefined, currency = "INR"): string {
  if (value == null || value === "") return PLACEHOLDER;
  const scaled = toScaled(value, 0);
  if (scaled === null) return PLACEHOLDER; // "NaN", "Infinity", garbage
  const negative = scaled < 0n;
  const code = (currency || "INR").toUpperCase();
  const [whole] = splitScaled(negative ? -scaled : scaled, 0, code === "INR");
  return `${negative ? "−" : ""}${currencySymbol(code)}${whole}`;
}

/** `"10.000" -> "10"`, `"1.500" -> "1.5"`, `"1200.250" -> "1,200.25"`. */
export function formatQuantity(value: DecimalString | null | undefined): string {
  if (value == null || value === "") return PLACEHOLDER;
  const parsed = parseDecimal(value);
  if (!parsed) return PLACEHOLDER;
  const scaled = toScaled(value, 3);
  if (scaled === null) return PLACEHOLDER; // "NaN", "Infinity", garbage
  const negative = scaled < 0n;
  const [whole, fraction] = splitScaled(negative ? -scaled : scaled, 3, false);
  const trimmed = fraction.replace(/0+$/, "");
  return `${negative ? "−" : ""}${whole}${trimmed ? `.${trimmed}` : ""}`;
}

/** Tax rate percent: `"12.00" -> "12%"`, `"5.50" -> "5.5%"`. */
export function formatPercent(value: DecimalString | null | undefined): string {
  if (value == null || value === "") return PLACEHOLDER;
  const scaled = toScaled(value, 2);
  if (scaled === null) return PLACEHOLDER; // "NaN", "Infinity", garbage
  const negative = scaled < 0n;
  const [whole, fraction] = splitScaled(negative ? -scaled : scaled, 2, false);
  const trimmed = fraction.replace(/0+$/, "");
  return `${negative ? "−" : ""}${whole}${trimmed ? `.${trimmed}` : ""}%`;
}

/** Match confidence in [0, 1] as a percentage with one decimal: `"0.9876" -> "98.8%"`. */
export function formatConfidence(value: DecimalString | null | undefined): string {
  if (value == null || value === "") return PLACEHOLDER;
  const tenthsOfPercent = toScaled(value, 3); // 0.9876 -> 988 (= 98.8%)
  if (tenthsOfPercent === null) return PLACEHOLDER;
  const magnitude = tenthsOfPercent < 0n ? -tenthsOfPercent : tenthsOfPercent;
  return `${magnitude / 10n}.${magnitude % 10n}%`;
}

/** Confidence as an integer 0–100 for meter widths (presentation only, not money). */
export function confidenceMeter(value: DecimalString | null | undefined): number {
  if (value == null) return 0;
  const scaled = toScaled(value, 2);
  if (scaled === null) return 0;
  const clamped = scaled < 0n ? 0n : scaled > 100n ? 100n : scaled;
  return Number(clamped);
}

// ---------------------------------------------------------------------------------------
// Dates, ids and labels
// ---------------------------------------------------------------------------------------

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** `"2026-12-15" -> "15 Dec 2026"` without timezone shifts. */
export function formatDate(value: string | null | undefined): string {
  if (!value) return PLACEHOLDER;
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value);
  if (!match) return value;
  const [, year, month, day] = match;
  return `${day} ${MONTHS[Number(month) - 1] ?? month} ${year}`;
}

export function formatRelativeTime(value: string | null | undefined, now = Date.now()): string {
  if (!value) return PLACEHOLDER;
  const then = Date.parse(value);
  if (Number.isNaN(then)) return value;
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 30) return `${days}d ago`;
  return formatDate(value.slice(0, 10));
}

/** Milliseconds as `MM:SS.t`. */
export function formatElapsed(ms: number): string {
  const safe = Number.isFinite(ms) ? Math.max(0, Math.floor(ms)) : 0;
  const minutes = Math.floor(safe / 60_000);
  const seconds = Math.floor((safe % 60_000) / 1000);
  const tenths = Math.floor((safe % 1000) / 100);
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${tenths}`;
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return PLACEHOLDER;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function shortId(id: string): string {
  return id.slice(0, 8).toUpperCase();
}

/** `"PRICE_CEILING_EXCEEDED" -> "Price ceiling exceeded"`. */
export function humanizeCode(code: string): string {
  const words = code.toLowerCase().split("_").filter(Boolean).join(" ");
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : code;
}

/** Plain-English resolver tier: exact SKU, alias, or the fuzzy + semantic (hybrid) tier. */
export function matchMethodLabel(method: string | null | undefined): string {
  switch (method) {
    case "EXACT_SKU":
      return "Exact match";
    case "ALIAS":
      return "Alias match";
    case "TRIGRAM":
    case "VECTOR":
      return "Fuzzy + semantic";
    case "LLM_ASSISTED":
      return "Model-assisted";
    case "MANUAL":
      return "Manual";
    default:
      return "Not in schedule";
  }
}

const RULE_LABELS: Readonly<Record<string, string>> = {
  PRICE_CEILING_EXCEEDED: "Above ceiling price",
  PRICE_ABOVE_CEILING: "Above ceiling price",
  DUPLICATE_CHARGE: "Duplicate charge",
  DURATION_ANOMALY: "Billed days exceed stay",
  ARITHMETIC_MISMATCH: "Line arithmetic error",
  LINE_ARITHMETIC_MISMATCH: "Line arithmetic error",
  GRAND_TOTAL_MISMATCH: "Grand total mismatch",
  TAX_SLAB_VIOLATION: "Wrong GST slab",
  TAX_RATE_MISMATCH: "Wrong GST slab",
  TAX_AMOUNT_MISMATCH: "Tax amount error",
  UNBUNDLED_CONSUMABLE: "Unbundled consumable",
};

/** `"PRICE_CEILING_EXCEEDED" -> "Above ceiling price"`. */
export function ruleLabel(code: string): string {
  return RULE_LABELS[code] ?? humanizeCode(code);
}

/** Regulatory source code as readable text: `"NPPA_DPCO_2025" -> "NPPA DPCO 2025"`. */
export function sourceLabel(code: string | null | undefined): string {
  return code ? code.replace(/_/g, " ") : PLACEHOLDER;
}

/**
 * Vendor names printed in capitals ("KESTREL CARE HOSPITAL") read as title case in the UI.
 * Mixed-case names are left exactly as printed.
 */
export function displayName(value: string): string {
  if (value !== value.toUpperCase() || !/[A-Z]/.test(value)) return value;
  return value.toLowerCase().replace(/(^|[\s(\/&-])([a-z])/g, (_, lead: string, letter: string) => lead + letter.toUpperCase());
}

export function padLine(lineNumber: number): string {
  return String(lineNumber).padStart(2, "0");
}

// ---------------------------------------------------------------------------------------
// Audit-status colour helpers (colour is reserved for audit status only)
// ---------------------------------------------------------------------------------------

export interface Tone {
  label: string;
  /** Raw hex for SVG strokes/fills. */
  hex: string;
  text: string;
  bg: string;
  border: string;
  dot: string;
}

export const VERDICT_TONES: Record<VerdictStatus, Tone> = {
  CRITICAL: {
    label: "Critical",
    hex: "#E5484D",
    text: "text-critical",
    bg: "bg-critical-soft",
    border: "border-critical-line",
    dot: "bg-critical",
  },
  WARNING: {
    label: "Warning",
    hex: "#E5A00D",
    text: "text-warning",
    bg: "bg-warning-soft",
    border: "border-warning-line",
    dot: "bg-warning",
  },
  VERIFIED: {
    label: "Fair",
    hex: "#30A46C",
    text: "text-verified",
    bg: "bg-verified-soft",
    border: "border-verified-line",
    dot: "bg-verified",
  },
  UNMATCHED: {
    label: "Unlisted",
    hex: "#A1A1AA",
    text: "text-fg-2",
    bg: "bg-neutral-soft",
    border: "border-line",
    dot: "bg-neutral",
  },
};

export function verdictTone(status: VerdictStatus): Tone {
  return VERDICT_TONES[status];
}

export function severityTone(severity: Severity): Tone {
  if (severity === "CRITICAL") return VERDICT_TONES.CRITICAL;
  if (severity === "WARNING") return VERDICT_TONES.WARNING;
  return { ...VERDICT_TONES.UNMATCHED, label: "Info" };
}

/** Sort rank: most severe first. */
export const VERDICT_RANK: Record<VerdictStatus, number> = {
  CRITICAL: 0,
  WARNING: 1,
  UNMATCHED: 2,
  VERIFIED: 3,
};
