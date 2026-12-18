"use client";

import { ArrowLeft, LoaderCircle, RotateCcw, X } from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";

import { AuditKpiStrip } from "@/components/AuditKpiStrip";
import { AuditLedgerTable } from "@/components/AuditLedgerTable";
import { CaseSidebar } from "@/components/CaseSidebar";
import { CommandPalette } from "@/components/CommandPalette";
import { DisputeDossierDrawer } from "@/components/DisputeDossierDrawer";
import { DocumentInspector } from "@/components/DocumentInspector";
import { HowItWorksModal } from "@/components/HowItWorksModal";
import { LineForensicDrawer, type DrawerSubject } from "@/components/LineForensicDrawer";
import { PipelineTelemetry, telemetryEntry, type TelemetryLogEntry } from "@/components/PipelineTelemetry";
import { ReferenceScheduleView } from "@/components/ReferenceScheduleView";
import { StatusBar, type HealthState } from "@/components/StatusBar";
import { TopCommandBar, type WorkspaceMode } from "@/components/TopCommandBar";
import { UploadDropzone } from "@/components/UploadDropzone";
import {
  ApiError,
  createSampleJob,
  deleteJob,
  getHealth,
  getJobReport,
  listJobs,
  retryJob,
  STAGE_PROGRESS,
  subscribeToJobEvents,
  type ProgressTransport,
} from "@/lib/api";
import { displayName, shortId } from "@/lib/format";
import { buildLedgerRows, documentLevelFindings, type Selection } from "@/lib/ledger";
import { SAMPLE_CASES } from "@/lib/samples";
import { DESKTOP_QUERY, useMediaQuery } from "@/lib/useMediaQuery";
import { cn, isEditableTarget } from "@/lib/utils";
import {
  isTerminal,
  type AuditReportResponse,
  type JobProgressEvent,
  type JobSummary,
  type JobUploadResponse,
  type SamplePreset,
} from "@/types/forensics";

const SPLIT_STORAGE_KEY = "veritas.split-ratio.v1";
const SPLIT_MIN = 0.28;
const SPLIT_MAX = 0.72;
const SPLIT_DEFAULT = 0.4;
const SPLIT_KEY_STEP = 0.02;
const LIST_REFRESH_MS = 4000;
const HEALTH_REFRESH_MS = 30_000;
const NOTICE_MS = 6000;
const LIVE_STAGES: ReadonlySet<string> = new Set([
  "OCR_EXTRACTION",
  "STRUCTURED_PARSING",
  "ENTITY_RESOLUTION",
  "FORENSIC_AUDIT",
]);

type MobileTab = "document" | "ledger";

function clampSplit(value: number): number {
  return Math.min(SPLIT_MAX, Math.max(SPLIT_MIN, value));
}

function messageOf(error: unknown, fallback: string): string {
  return error instanceof ApiError ? error.message : fallback;
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

function readLocationState(): { mode: WorkspaceMode; jobId: string | null } {
  const params = new URLSearchParams(window.location.search);
  return {
    mode: params.get("view") === "reference" ? "reference" : "audit",
    jobId: params.get("case") || null,
  };
}

function buildUrl(nextMode: WorkspaceMode, nextJobId: string | null): string {
  const url = new URL(window.location.href);
  if (nextJobId) url.searchParams.set("case", nextJobId);
  else url.searchParams.delete("case");
  if (nextMode === "reference") url.searchParams.set("view", "reference");
  else url.searchParams.delete("view");
  return `${url.pathname}${url.search}${url.hash}`;
}

export default function WorkstationPage() {
  const isDesktop = useMediaQuery(DESKTOP_QUERY);

  // History
  const [jobs, setJobs] = useState<JobSummary[]>([]);
  const [jobsLoading, setJobsLoading] = useState(true);
  const [jobsError, setJobsError] = useState<string | null>(null);

  // Active case
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [report, setReport] = useState<AuditReportResponse | null>(null);
  const [reportError, setReportError] = useState<string | null>(null);

  // Live pipeline progress
  const [live, setLive] = useState<JobProgressEvent | null>(null);
  const [transport, setTransport] = useState<ProgressTransport>("closed");
  const [log, setLog] = useState<TelemetryLogEntry[]>([]);
  const [lastActiveStage, setLastActiveStage] = useState<string | null>(null);
  const [retrying, setRetrying] = useState(false);

  // Selection and navigation
  const [selection, setSelection] = useState<Selection | null>(null);
  const [page, setPage] = useState(1);
  const visibleRowsRef = useRef<string[]>([]);
  const searchInputRef = useRef<HTMLInputElement>(null);

  // Chrome
  const [mode, setMode] = useState<WorkspaceMode>("audit");
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [dossierOpen, setDossierOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [drawerOpen, setDrawerOpen] = useState(true);
  const [mobileTab, setMobileTab] = useState<MobileTab>("ledger");
  const [split, setSplit] = useState(SPLIT_DEFAULT);
  const splitValueRef = useRef(SPLIT_DEFAULT);
  const splitContainerRef = useRef<HTMLDivElement>(null);
  const [dragging, setDragging] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [health, setHealth] = useState<HealthState>({ kind: "checking" });

  // ----------------------------------------------------------------------- bootstrap

  useEffect(() => {
    const initial = readLocationState();
    if (initial.jobId) setActiveJobId(initial.jobId);
    if (initial.mode === "reference") setMode("reference");
    const stored = Number.parseFloat(window.localStorage.getItem(SPLIT_STORAGE_KEY) ?? "");
    if (Number.isFinite(stored)) {
      splitValueRef.current = clampSplit(stored);
      setSplit(splitValueRef.current);
    }
    if (!window.matchMedia(DESKTOP_QUERY).matches) setSidebarOpen(false);
  }, []);

  // Browser Back / Forward sync without full page reloads.
  useEffect(() => {
    const onPopState = () => {
      const next = readLocationState();
      setPaletteOpen(false);
      setHelpOpen(false);
      setMode(next.mode);
      setActiveJobId(next.jobId);
      if (!window.matchMedia(DESKTOP_QUERY).matches) setSidebarOpen(false);
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  // Shrinking a desktop window below the breakpoint turns the sidebar into an overlay: close it.
  const wasDesktopRef = useRef(isDesktop);
  useEffect(() => {
    if (wasDesktopRef.current && !isDesktop) setSidebarOpen(false);
    wasDesktopRef.current = isDesktop;
  }, [isDesktop]);

  const checkHealth = useCallback(async (signal?: AbortSignal) => {
    try {
      const result = await getHealth(signal);
      setHealth({ kind: result.status === "ok" ? "ok" : "degraded", health: result });
    } catch (error) {
      if (!isAbort(error)) setHealth({ kind: "offline" });
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void checkHealth(controller.signal);
    const timer = setInterval(() => void checkHealth(), HEALTH_REFRESH_MS);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [checkHealth]);

  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  const commitUrl = useCallback(
    (nextMode: WorkspaceMode, nextJobId: string | null, kind: "push" | "replace" = "push") => {
      const next = buildUrl(nextMode, nextJobId);
      const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
      if (next === current) return;
      if (kind === "push") window.history.pushState(null, "", next);
      else window.history.replaceState(null, "", next);
    },
    [],
  );

  // ----------------------------------------------------------------------- history

  const refreshJobs = useCallback(async (quiet = false) => {
    if (!quiet) setJobsLoading(true);
    try {
      setJobs(await listJobs());
      setJobsError(null);
    } catch (error) {
      setJobsError(messageOf(error, "Could not load history."));
    } finally {
      setJobsLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshJobs();
  }, [refreshJobs]);

  const anyInFlight = jobs.some((job) => !isTerminal(job.status));
  useEffect(() => {
    if (!anyInFlight) return;
    const timer = setInterval(() => void refreshJobs(true), LIST_REFRESH_MS);
    return () => clearInterval(timer);
  }, [anyInFlight, refreshJobs]);

  // ----------------------------------------------------------------------- active case

  useEffect(() => {
    setSelection(null);
    setDossierOpen(false);
    setPage(1);
    setLive(null);
    setLog([]);
    setLastActiveStage(null);
    setReportError(null);
    if (!activeJobId) {
      setReport(null);
      setTransport("closed");
      return;
    }

    const jobId = activeJobId;
    const controller = new AbortController();
    let cancelled = false;
    let unsubscribe: (() => void) | null = null;
    setReport((previous) => (previous?.job_id === jobId ? previous : null));

    const loadFinal = async () => {
      try {
        const final = await getJobReport(jobId);
        if (!cancelled) setReport(final);
      } catch (error) {
        if (!cancelled) setReportError(messageOf(error, "Could not load the final report."));
      }
      void refreshJobs(true);
    };

    getJobReport(jobId, controller.signal)
      .then((initial) => {
        if (cancelled) return;
        setReport(initial);
        if (isTerminal(initial.status)) return;
        if (LIVE_STAGES.has(initial.current_stage)) setLastActiveStage(initial.current_stage);
        unsubscribe = subscribeToJobEvents(jobId, {
          onEvent: (event) => {
            if (cancelled) return;
            setLive(event);
            setLog((previous) => [...previous.slice(-49), telemetryEntry(event)]);
            if (LIVE_STAGES.has(event.current_stage)) setLastActiveStage(event.current_stage);
            if (isTerminal(event.status)) void loadFinal();
          },
          onTransportChange: (next) => {
            if (!cancelled) setTransport(next);
          },
          onError: (error) => {
            if (!cancelled) setReportError(error.message);
          },
        });
      })
      .catch((error: unknown) => {
        if (cancelled || isAbort(error)) return;
        setReportError(
          error instanceof ApiError && error.status === 404
            ? "This audit no longer exists."
            : messageOf(error, "Could not load the audit."),
        );
      });

    return () => {
      cancelled = true;
      controller.abort();
      unsubscribe?.();
    };
  }, [activeJobId, reloadToken, refreshJobs]);

  // ----------------------------------------------------------------------- derived

  const rows = useMemo(() => buildLedgerRows(report), [report]);
  const docFindings = useMemo(() => documentLevelFindings(report), [report]);
  const totalPages = Math.max(1, report?.total_pages ?? 1);
  const completed = report?.status === "COMPLETED";
  const selectedRowId = selection?.kind === "row" ? selection.id : null;
  const selectedFindingIndex = selection?.kind === "finding" ? selection.index : null;

  const activeJobSummary = useMemo(
    () => (activeJobId ? jobs.find((job) => job.job_id === activeJobId) ?? null : null),
    [jobs, activeJobId],
  );

  const drawerSubject = useMemo<DrawerSubject>(() => {
    if (selection?.kind === "row") {
      const row = rows.find((candidate) => candidate.id === selection.id);
      return row ? { kind: "row", row } : null;
    }
    if (selection?.kind === "finding") {
      const finding = docFindings[selection.index];
      return finding ? { kind: "finding", finding, index: selection.index } : null;
    }
    return null;
  }, [selection, rows, docFindings]);

  // ----------------------------------------------------------------------- actions

  const selectRow = useCallback(
    (rowId: string) => {
      setSelection({ kind: "row", id: rowId });
      const row = rows.find((candidate) => candidate.id === rowId);
      if (row) setPage(row.pageNumber);
      setDrawerOpen(true);
    },
    [rows],
  );

  const selectDocumentFinding = useCallback((index: number) => {
    setSelection({ kind: "finding", index });
    setDrawerOpen(true);
  }, []);

  /** Step through the ledger in its on-screen (filtered, sorted) order. */
  const stepRow = useCallback(
    (step: 1 | -1) => {
      const ids = visibleRowsRef.current;
      if (ids.length === 0) return;
      const current = selectedRowId ? ids.indexOf(selectedRowId) : -1;
      const nextIndex =
        current === -1 ? (step > 0 ? 0 : ids.length - 1) : Math.min(ids.length - 1, Math.max(0, current + step));
      const nextId = ids[nextIndex];
      if (nextId) selectRow(nextId);
    },
    [selectedRowId, selectRow],
  );

  const changePage = useCallback(
    (next: number) => setPage(Math.min(totalPages, Math.max(1, next))),
    [totalPages],
  );

  const goHome = useCallback(
    (replace = false) => {
      setPaletteOpen(false);
      setMode("audit");
      setActiveJobId(null);
      commitUrl("audit", null, replace ? "replace" : "push");
      if (!window.matchMedia(DESKTOP_QUERY).matches) setSidebarOpen(false);
    },
    [commitUrl],
  );

  const startNewAudit = useCallback(() => goHome(false), [goHome]);

  const changeMode = useCallback(
    (nextMode: WorkspaceMode) => {
      setMode(nextMode);
      commitUrl(nextMode, activeJobId, "push");
    },
    [activeJobId, commitUrl],
  );

  const openCase = useCallback(
    (jobId: string) => {
      setMode("audit");
      if (jobId === activeJobId) {
        if (mode === "audit") setReloadToken((token) => token + 1);
      } else {
        setActiveJobId(jobId);
      }
      commitUrl("audit", jobId, "push");
      if (!window.matchMedia(DESKTOP_QUERY).matches) setSidebarOpen(false);
    },
    [activeJobId, mode, commitUrl],
  );

  const handleUploaded = useCallback(
    (response: JobUploadResponse) => {
      setNotice(
        response.cached
          ? "This exact file was audited before, so its saved result is open. Tick “Skip cache” to run it again."
          : "Bill uploaded. The audit is running.",
      );
      setMobileTab("ledger");
      openCase(response.job_id);
      void refreshJobs(true);
    },
    [openCase, refreshJobs],
  );

  /** Queue a server-rendered sample invoice; errors propagate to the launching control. */
  const launchSample = useCallback(
    async (preset: SamplePreset) => {
      const response = await createSampleJob(preset);
      const sample = SAMPLE_CASES.find((candidate) => candidate.preset === preset);
      setMobileTab("ledger");
      openCase(response.job_id);
      setNotice(`Sample “${sample?.title ?? preset}” is being audited.`);
      void refreshJobs(true);
    },
    [openCase, refreshJobs],
  );

  const closePalette = useCallback(() => setPaletteOpen(false), []);
  const closeDossier = useCallback(() => setDossierOpen(false), []);
  const closeHelp = useCallback(() => setHelpOpen(false), []);

  /** Re-run a failed or stalled audit from the stored document (POST /jobs/{id}/retry). */
  const retryActive = useCallback(async () => {
    if (!report) return;
    setRetrying(true);
    try {
      const response = await retryJob(report.job_id);
      setNotice("Running the audit again with the stored document.");
      openCase(response.job_id);
      void refreshJobs(true);
    } catch (error) {
      if (error instanceof ApiError && (error.status === 404 || error.status === 410)) {
        // The job or its stored file is gone: the only way forward is a fresh upload.
        setNotice(
          error.status === 404
            ? "This audit no longer exists. Upload the bill again to re-run it."
            : "The original file is no longer stored. Upload the bill again to re-run it.",
        );
        goHome(true);
      } else {
        setNotice(`Retry failed: ${messageOf(error, "unexpected error")}`);
      }
    } finally {
      setRetrying(false);
    }
  }, [report, openCase, refreshJobs, goHome]);

  const handleDelete = useCallback(
    async (jobId: string) => {
      try {
        await deleteJob(jobId);
        setNotice(`Audit ${shortId(jobId)} deleted.`);
        if (jobId === activeJobId) {
          setActiveJobId(null);
          commitUrl(mode, null, "replace");
        }
      } catch (error) {
        setNotice(`Delete failed: ${messageOf(error, "unexpected error")}`);
      } finally {
        void refreshJobs(true);
      }
    },
    [activeJobId, mode, commitUrl, refreshJobs],
  );

  // ----------------------------------------------------------------------- keyboard

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setHelpOpen(false);
        setPaletteOpen((open) => !open);
        return;
      }
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      // Open dialogs own the keyboard (each handles its own Esc).
      if (paletteOpen || dossierOpen || helpOpen) return;
      if (isEditableTarget(event.target)) return;

      switch (event.key) {
        case "?":
          event.preventDefault();
          setHelpOpen(true);
          return;
        case "u":
        case "U":
          event.preventDefault();
          startNewAudit();
          return;
        case "Escape":
          setSelection(null);
          return;
      }
      if (!completed || mode !== "audit") return;

      switch (event.key) {
        case "/":
          event.preventDefault();
          if (!isDesktop) setMobileTab("ledger");
          requestAnimationFrame(() => searchInputRef.current?.focus());
          return;
        case "ArrowDown":
        case "ArrowUp":
          if (visibleRowsRef.current.length === 0) return;
          event.preventDefault();
          stepRow(event.key === "ArrowDown" ? 1 : -1);
          return;
        case "[":
          event.preventDefault();
          changePage(page - 1);
          return;
        case "]":
          event.preventDefault();
          changePage(page + 1);
          return;
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [paletteOpen, dossierOpen, helpOpen, mode, completed, isDesktop, stepRow, changePage, page, startNewAudit]);

  // ----------------------------------------------------------------------- split pane

  const applySplit = useCallback((value: number, persist: boolean) => {
    const clamped = clampSplit(value);
    splitValueRef.current = clamped;
    setSplit(clamped);
    if (persist) window.localStorage.setItem(SPLIT_STORAGE_KEY, clamped.toFixed(4));
  }, []);

  const onSplitPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    setDragging(true);
  };
  const onSplitPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragging || !splitContainerRef.current) return;
    const rect = splitContainerRef.current.getBoundingClientRect();
    if (rect.width > 0) applySplit((event.clientX - rect.left) / rect.width, false);
  };
  const endSplitDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragging) return;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    setDragging(false);
    applySplit(splitValueRef.current, true);
  };
  const onSplitKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const keys: Record<string, number> = {
      ArrowLeft: splitValueRef.current - SPLIT_KEY_STEP,
      ArrowRight: splitValueRef.current + SPLIT_KEY_STEP,
      Home: SPLIT_MIN,
      End: SPLIT_MAX,
      Enter: SPLIT_DEFAULT,
    };
    const next = keys[event.key];
    if (next === undefined) return;
    event.preventDefault();
    applySplit(next, true);
  };

  useEffect(() => {
    if (!dragging) return;
    const { style } = document.body;
    style.cursor = "col-resize";
    style.userSelect = "none";
    return () => {
      style.cursor = "";
      style.userSelect = "";
    };
  }, [dragging]);

  // ----------------------------------------------------------------------- render

  const renderWorkstation = (current: AuditReportResponse) => {
    const inspector = (
      <DocumentInspector
        jobId={current.job_id}
        totalPages={totalPages}
        page={page}
        onPageChange={changePage}
        rows={rows}
        selectedRowId={selectedRowId}
        onSelectRow={selectRow}
        currency={current.currency}
      />
    );
    const ledgerColumn = (
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="min-h-0 flex-1">
          <AuditLedgerTable
            rows={rows}
            documentFindings={docFindings}
            currency={current.currency}
            multiPage={totalPages > 1}
            selectedRowId={selectedRowId}
            selectedFindingIndex={selectedFindingIndex}
            onSelectRow={selectRow}
            onSelectDocumentFinding={selectDocumentFinding}
            visibleRowsRef={visibleRowsRef}
            searchInputRef={searchInputRef}
          />
        </div>
        <LineForensicDrawer
          subject={drawerSubject}
          currency={current.currency}
          open={drawerOpen}
          onToggleOpen={() => setDrawerOpen((open) => !open)}
          onClear={() => setSelection(null)}
          onStep={stepRow}
        />
      </div>
    );

    return (
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <AuditKpiStrip report={current} rows={rows} onOpenDispute={() => setDossierOpen(true)} />

        {isDesktop ? (
          <div ref={splitContainerRef} className="flex min-h-0 flex-1">
            <div className="min-h-0 min-w-0 shrink-0" style={{ width: `${(split * 100).toFixed(3)}%` }}>
              {inspector}
            </div>
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="Resize document and ledger panes"
              aria-valuemin={SPLIT_MIN * 100}
              aria-valuemax={SPLIT_MAX * 100}
              aria-valuenow={Math.round(split * 100)}
              tabIndex={0}
              onPointerDown={onSplitPointerDown}
              onPointerMove={onSplitPointerMove}
              onPointerUp={endSplitDrag}
              onPointerCancel={endSplitDrag}
              onDoubleClick={() => applySplit(SPLIT_DEFAULT, true)}
              onKeyDown={onSplitKeyDown}
              title="Drag to resize · double-click to reset"
              className="group relative z-10 flex w-1 shrink-0 cursor-col-resize touch-none justify-center focus-visible:outline-none"
            >
              <span
                className={cn(
                  "h-full w-px bg-white/[0.08] transition-colors group-hover:bg-white/30 group-focus-visible:bg-white/40",
                  dragging && "bg-white/30",
                )}
              />
            </div>
            {ledgerColumn}
          </div>
        ) : (
          <>
            <div className="flex h-9 shrink-0 border-b border-line-subtle bg-chrome" role="tablist" aria-label="Workspace view">
              {(
                [
                  ["document", "Document"],
                  ["ledger", "Audit Ledger"],
                ] as const
              ).map(([key, label]) => {
                const active = mobileTab === key;
                return (
                  <button
                    key={key}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setMobileTab(key)}
                    className={cn(
                      "relative flex-1 text-[13px] transition-colors",
                      active ? "text-fg" : "text-fg-2 hover:text-fg",
                    )}
                  >
                    {label}
                    {active && <span className="absolute inset-x-0 -bottom-px h-0.5 bg-fg" />}
                  </button>
                );
              })}
            </div>
            <div className="flex min-h-0 flex-1 flex-col">{mobileTab === "document" ? inspector : ledgerColumn}</div>
          </>
        )}
      </div>
    );
  };

  const renderCaseHeader = () => {
    const title = report
      ? report.vendor_name
        ? displayName(report.vendor_name)
        : report.filename
      : activeJobSummary
        ? activeJobSummary.vendor_name
          ? displayName(activeJobSummary.vendor_name)
          : activeJobSummary.filename
        : "Audit";
    const rawFilename = report?.vendor_name
      ? report.filename
      : activeJobSummary?.vendor_name
        ? activeJobSummary.filename
        : null;
    const secondaryFilename = rawFilename && rawFilename !== title ? rawFilename : null;

    return (
      <div className="flex h-9 shrink-0 items-center gap-2 border-b border-line-subtle bg-chrome px-4">
        <button
          type="button"
          onClick={startNewAudit}
          className="-ml-1.5 flex shrink-0 items-center gap-1.5 rounded px-1.5 py-1 text-[12px] text-fg-2 transition-colors hover:bg-hover hover:text-fg"
          title="Back to Home (U)"
        >
          <ArrowLeft size={13} />
          <span>Home</span>
        </button>
        <span className="shrink-0 text-[12px] text-fg-4" aria-hidden="true">
          /
        </span>
        <span className="min-w-0 truncate text-[12.5px] font-medium text-fg" title={title}>
          {title}
        </span>
        {secondaryFilename && (
          <span className="hidden min-w-0 truncate text-[12px] text-fg-3 sm:inline" title={secondaryFilename}>
            {secondaryFilename}
          </span>
        )}
      </div>
    );
  };

  const renderMain = () => {
    if (mode === "reference") return <ReferenceScheduleView />;

    if (!activeJobId) {
      return (
        <div className="h-full overflow-y-auto">
          <UploadDropzone onUploaded={handleUploaded} onLaunchSample={launchSample} />
        </div>
      );
    }

    let body;
    if (!report) {
      if (reportError) {
        body = (
          <div className="h-full overflow-y-auto px-6">
            <div className="mx-auto mt-16 w-full max-w-[440px] rounded-lg border border-line bg-surface p-4">
              <h2 className="text-[13px] font-medium text-fg">Audit unavailable</h2>
              <p className="mt-1 text-[12px] text-fg-2">{reportError}</p>
              <div className="mt-4 flex gap-2">
                <button
                  type="button"
                  onClick={() => setReloadToken((token) => token + 1)}
                  className="flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12.5px] text-fg hover:border-line-strong hover:bg-hover"
                >
                  <RotateCcw size={13} /> Retry
                </button>
                <button
                  type="button"
                  onClick={startNewAudit}
                  className="flex h-8 items-center gap-1.5 rounded px-3 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg"
                >
                  <X size={13} /> Close
                </button>
              </div>
            </div>
          </div>
        );
      } else {
        body = (
          <div className="flex h-full items-center justify-center gap-2 text-[12px] text-fg-3">
            <LoaderCircle size={14} className="animate-spin" /> Loading audit…
          </div>
        );
      }
    } else if (report.status !== "COMPLETED") {
      const status = live?.status ?? report.status;
      const stage = live?.current_stage ?? report.current_stage;
      body = (
        <div className="h-full min-h-0 flex-1 overflow-y-auto">
          <PipelineTelemetry
            title={report.vendor_name ? displayName(report.vendor_name) : report.filename}
            status={status}
            stage={stage}
            progress={live?.progress_pct ?? STAGE_PROGRESS[report.current_stage] ?? 0}
            lastActiveStage={lastActiveStage}
            errorMessage={live?.error_message ?? report.error_message ?? reportError}
            startedAt={report.created_at}
            finishedAt={isTerminal(status) ? (live?.emitted_at ?? report.updated_at) : null}
            transport={transport}
            log={log}
            retrying={retrying}
            onRetry={() => void retryActive()}
            onBack={startNewAudit}
            onDelete={() => void handleDelete(report.job_id)}
          />
        </div>
      );
    } else {
      body = renderWorkstation(report);
    }

    return (
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        {renderCaseHeader()}
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">{body}</div>
      </div>
    );
  };

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-canvas text-fg">
      <TopCommandBar
        mode={mode}
        onModeChange={changeMode}
        onGoHome={startNewAudit}
        onOpenPalette={() => setPaletteOpen(true)}
        showNewAudit={mode === "reference" || activeJobId !== null}
        onNewAudit={startNewAudit}
        sidebarOpen={sidebarOpen}
        onToggleSidebar={() => setSidebarOpen((open) => !open)}
        helpOpen={helpOpen}
        onOpenHelp={() => setHelpOpen(true)}
      />

      <div className="relative flex min-h-0 min-w-0 flex-1">
        <CaseSidebar
          jobs={jobs}
          loading={jobsLoading}
          error={jobsError}
          activeJobId={mode === "audit" ? activeJobId : null}
          isHomeActive={mode === "audit" && activeJobId === null}
          open={sidebarOpen}
          onHome={startNewAudit}
          onSelect={openCase}
          onDelete={handleDelete}
          onRefresh={() => void refreshJobs()}
        />
        {sidebarOpen && !isDesktop && (
          <div className="fade-in absolute inset-0 z-30 bg-black/60" onClick={() => setSidebarOpen(false)} aria-hidden="true" />
        )}
        <main className="flex min-h-0 min-w-0 flex-1 flex-col">{renderMain()}</main>
      </div>

      <StatusBar health={health} onRecheck={() => void checkHealth()} />

      {notice && (
        <div
          role="status"
          aria-live="polite"
          className="fade-in fixed right-4 bottom-10 z-40 flex max-w-[360px] items-start gap-3 rounded-md border border-line bg-surface px-3 py-2.5 text-[12px] text-fg shadow-[0_8px_24px_rgba(0,0,0,0.5)]"
        >
          <span className="min-w-0 flex-1 leading-snug">{notice}</span>
          <button
            type="button"
            onClick={() => setNotice(null)}
            className="-m-1 shrink-0 rounded p-1 text-fg-3 hover:bg-hover hover:text-fg"
            aria-label="Dismiss"
          >
            <X size={12} />
          </button>
        </div>
      )}

      {paletteOpen && (
        <CommandPalette
          onClose={closePalette}
          jobs={jobs}
          activeJobId={activeJobId}
          mode={mode}
          onOpenCase={openCase}
          onLaunchSample={launchSample}
          onModeChange={changeMode}
          onNewAudit={startNewAudit}
        />
      )}

      {helpOpen && <HowItWorksModal onClose={closeHelp} />}

      {dossierOpen && report?.status === "COMPLETED" && mode === "audit" && (
        <DisputeDossierDrawer
          report={report}
          onClose={closeDossier}
          polishAvailable={health.kind !== "offline" && health.kind !== "checking" && health.health.extraction_mode.startsWith("claude:")}
        />
      )}
    </div>
  );
}
