"use client";

import { RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { cn } from "@/lib/utils";
import type { HealthResponse } from "@/types/forensics";

export type HealthState =
  | { kind: "checking" }
  | { kind: "ok" | "degraded"; health: HealthResponse }
  | { kind: "offline" };

interface StatusBarProps {
  health: HealthState;
  onRecheck: () => void;
}

const SUMMARY: Record<HealthState["kind"], { label: string; dot: string }> = {
  checking: { label: "Checking services…", dot: "bg-neutral" },
  ok: { label: "All systems operational", dot: "bg-verified" },
  degraded: { label: "Degraded service", dot: "bg-warning" },
  offline: { label: "Backend offline", dot: "bg-critical" },
};

function extractionLabel(mode: string): string {
  return mode.startsWith("claude:") ? "Claude extraction" : "Structured parser";
}

function ServiceRow({ label, up }: { label: string; up: boolean | null }) {
  return (
    <div className="flex items-center justify-between gap-6 py-1">
      <span className="text-fg-2">{label}</span>
      <span className="flex items-center gap-1.5">
        <span
          className={cn("size-1.5 rounded-full", up === null ? "bg-neutral" : up ? "bg-verified" : "bg-critical")}
        />
        <span className={up === false ? "text-critical" : "text-fg"}>
          {up === null ? "Unknown" : up ? "Operational" : "Down"}
        </span>
      </span>
    </div>
  );
}

/** 28 px status strip: one health summary (with a details popover) and the app version. */
export function StatusBar({ health, onRecheck }: StatusBarProps) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const summary = SUMMARY[health.kind];
  const details = health.kind === "ok" || health.kind === "degraded" ? health.health : null;
  const offline = health.kind === "offline";

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <footer className="flex h-7 shrink-0 items-center justify-between border-t border-line-subtle bg-chrome px-3 text-[11px]">
      <div ref={rootRef} className="relative">
        <button
          type="button"
          onClick={() => setOpen((value) => !value)}
          aria-expanded={open}
          aria-haspopup="dialog"
          className="flex h-5 items-center gap-2 rounded px-1.5 text-fg-2 transition-colors hover:bg-hover hover:text-fg"
        >
          <span className={cn("size-1.5 rounded-full", summary.dot)} />
          {summary.label}
        </button>

        {open && (
          <div
            role="dialog"
            aria-label="Service status"
            className="fade-in absolute bottom-full left-0 z-50 mb-2 w-[260px] rounded-md border border-line bg-surface p-3 text-[12px] shadow-[0_12px_32px_rgba(0,0,0,0.55)]"
          >
            <div className="mb-1.5 flex items-center justify-between">
              <span className="text-[12px] font-medium text-fg">Service status</span>
              <button
                type="button"
                onClick={onRecheck}
                className="flex size-6 items-center justify-center rounded text-fg-3 hover:bg-hover hover:text-fg"
                aria-label="Check again"
                title="Check again"
              >
                <RefreshCw size={12} />
              </button>
            </div>
            <ServiceRow label="API" up={details ? true : offline ? false : null} />
            <ServiceRow label="PostgreSQL" up={details ? details.database : offline ? false : null} />
            <ServiceRow label="Redis" up={details ? details.redis : offline ? false : null} />
            <div className="mt-1.5 flex items-center justify-between gap-6 border-t border-line-subtle pt-2">
              <span className="text-fg-2">Extraction</span>
              <span className="text-fg">{details ? extractionLabel(details.extraction_mode) : "—"}</span>
            </div>
          </div>
        )}
      </div>

      <span className="num text-fg-3">v{details?.version ?? "0.1.0"}</span>
    </footer>
  );
}
