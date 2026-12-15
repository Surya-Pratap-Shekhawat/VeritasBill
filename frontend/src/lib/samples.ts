/**
 * The three live sample cases rendered by `backend/app/services/sample_generator.py`.
 * The violation list describes what each synthetic bill was built to contain; the verdicts
 * themselves always come from the backend rule engine.
 */

import type { SamplePreset } from "@/types/forensics";

export interface SampleCase {
  preset: SamplePreset;
  title: string;
  vendor: string;
  /** Plain-English summary of the traps planted in the bill, for first-time users. */
  description: string;
  /** Distinct deterministic rules the bill trips. */
  violations: readonly string[];
}

export const SAMPLE_CASES: readonly SampleCase[] = [
  {
    preset: "hospital",
    title: "Hospital & ICU Bill",
    vendor: "Kestrel Care Hospital · 3-day stay",
    description: "Catches NPPA drug markup, duplicate CBC test, unbundled gloves & extra ICU days.",
    violations: ["NPPA price ceiling", "Duplicate CBC", "Unbundled gloves", "5 ICU days vs 3-day stay"],
  },
  {
    preset: "diagnostic",
    title: "Diagnostic & Tax Audit",
    vendor: "Northwind Diagnostics & Day Surgery",
    description: "Catches 18% GST charged on exempt tests, billed syringes & gauze, and an inflated line total.",
    violations: ["18% GST on exempt tests", "Unbundled syringes & gauze", "Inflated line total"],
  },
  {
    preset: "auto",
    title: "Auto Repair Invoice",
    vendor: "Ironleaf Motors Authorised Service",
    description: "Catches OEM brake-pad markup, a wheel alignment billed twice, and a padded grand total.",
    violations: ["OEM brake pad markup", "Duplicate wheel alignment", "Padded grand total"],
  },
];
