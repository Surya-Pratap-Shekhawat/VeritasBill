/**
 * The three sample invoices rendered by `backend/app/services/sample_generator.py`.
 * Names, issue counts and overcharges match what the generator plants and what the rule
 * engine reported in verified runs; the live audit always recomputes them from scratch.
 */

import type { DecimalString, SamplePreset } from "@/types/forensics";

export interface SampleCase {
  preset: SamplePreset;
  title: string;
  /** Facility as printed on the generated PDF (title case). */
  vendor: string;
  /** The kinds of issue planted in the bill, in plain words. */
  checks: string;
  /** Findings the generator plants (one per flagged line, plus document-level ones). */
  issueCount: number;
  /** Overcharge the engine reported for this bill in verified runs (an estimate here). */
  expectedOvercharge: DecimalString;
}

export const SAMPLE_CASES: readonly SampleCase[] = [
  {
    preset: "hospital",
    title: "Hospital & ICU Bill",
    vendor: "Kestrel Care Multispeciality Hospital",
    checks: "Drug ceilings, duplicate test, ICU days",
    issueCount: 5,
    expectedOvercharge: "11845.20",
  },
  {
    preset: "diagnostic",
    title: "Diagnostic & Surgery Bill",
    vendor: "Northwind Diagnostics & Day Surgery Centre",
    checks: "GST slabs, unbundled items, line total",
    issueCount: 5,
    expectedOvercharge: "781.10",
  },
  {
    preset: "auto",
    title: "Auto Service Invoice",
    vendor: "Ironleaf Motors Authorised Service Centre",
    checks: "OEM parts, duplicate labor, padded total",
    issueCount: 3,
    expectedOvercharge: "3905.00",
  },
];
