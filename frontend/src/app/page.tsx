"use client";

import { LoaderCircle, RotateCcw, X } from "lucide-react";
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
import { LineForensicDrawer, type DrawerSubject } from "@/components/LineForensicDrawer";
import { PipelineTelemetry, telemetryEntry, type TelemetryLogEntry } from "@/components/PipelineTelemetry";
import { ReferenceScheduleView } from "@/components/ReferenceScheduleView";
import { TopCommandBar, type WorkspaceMode } from "@/components/TopCommandBar";
import { UploadDropzone } from "@/components/UploadDropzone";
import {
  ApiError,
  createSampleJob,
  deleteJob,
  fetchOriginalFile,
  getHealth,
  getJobReport,
  listJobs,
  STAGE_PROGRESS,
  subscribeToJobEvents,
  uploadBill,
  type ProgressTransport,
} from "@/lib/api";
import { shortId } from "@/lib/format";
import { SAMPLE_CASES } from "@/lib/samples";
import { buildLedgerRows, documentLevelFindings, type Selection } from "@/lib/ledger";
import { DESKTOP_QUERY, useMediaQuery } from "@/lib/useMediaQuery";
import { cn, isEditableTarget } from "@/lib/utils";
import {
  isTerminal,
  type AuditReportResponse,
  type HealthResponse,
  type JobProgressEvent,
  type JobSummary,
  type JobUploadResponse,
  type SamplePreset,
} from "@/types/forensics";

const SPLIT_STORAGE_KEY = "veritas.split-ratio.v1";
const SPLIT_MIN = 0.28;
const SPLIT_MAX = 0.72;
const SPLIT_DEFAULT = 0.44;
const SPLIT_KEY_STEP = 0.02;
const LIST_REFRESH_MS = 4000;
const NOTICE_MS = 6000;
const LIVE_STAGES: ReadonlySet<string> = new Set([
  "OCR_EXTRACTION",
  "STRUCTURED_PARSING",
  "ENTITY_RESOLUTION",
  "FORENSIC_AUDIT",
]);

type MobileTab = "document" | "ledger" | "proof";

function clampSplit(value: number): number {
  return Math.min(SPLIT_MAX, Math.max(SPLIT_MIN, value));
}

function messageOf(error: unknown, fallback: string): string {
  return error instanceof ApiError ? error.message : fallback;
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

export default function WorkstationPage() {
  const isDesktop = useMediaQuery(DESKTOP_QUERY);

  // Case history
  const [jobs, setJobs] = useState<JobSummary[]>([]);
  const [jobsLoading, setJobsLoading] = useState(true);
  const [jobsError, setJobsError] = useState<string | null>(null);

  // Active case
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [report, setReport] = useState<AuditReportResponse | null>(null);
  const [reportLoading, setReportLoading] = useState(false);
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

  // Workstation chrome
  const [mode, setMode] = useState<WorkspaceMode>("audit");
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [dossierOpen, setDossierOpen] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(true);
  const [mobileTab, setMobileTab] = useState<MobileTab>("ledger");
  const [split, setSplit] = useState(SPLIT_DEFAULT);
  const splitValueRef = useRef(SPLIT_DEFAULT);
  const splitContainerRef = useRef<HTMLDivElement>(null);
  const [dragging, setDragging] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthDown, setHealthDown] = useState(false);

  // ----------------------------------------------------------------------- bootstrap

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const fromUrl = params.get("case");
    if (fromUrl) setActiveJobId(fromUrl);
    if (params.get("view") === "reference") setMode("reference");
    const stored = Number.parseFloat(window.localStorage.getItem(SPLIT_STORAGE_KEY) ?? "");
    if (Number.isFinite(stored)) {
      splitValueRef.current = clampSplit(stored);
      setSplit(splitValueRef.current);
    }
    if (!window.matchMedia(DESKTOP_QUERY).matches) setSidebarOpen(false);

    const controller = new AbortController();
    getHealth(controller.signal)
      .then((result) => {
        setHealth(result);
        setHealthDown(result.status !== "ok");
      })
      .catch((error: unknown) => {
        if (!isAbort(error)) setHealthDown(true);
      });
    return () => controller.abort();
  }, []);

  // Deep link: ?case=<job id>&view=reference
  useEffect(() => {
    const url = new URL(window.location.href);
    if (activeJobId) url.searchParams.set("case", activeJobId);
    else url.searchParams.delete("case");
    if (mode === "reference") url.searchParams.set("view", "reference");
    else url.searchParams.delete("view");
    window.history.replaceState(null, "", url);
  }, [activeJobId, mode]);

  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  // ----------------------------------------------------------------------- case list

  const refreshJobs = useCallback(async (quiet = false) => {
    if (!quiet) setJobsLoading(true);
    try {
      setJobs(await listJobs());
      setJobsError(null);
    } catch (error) {
      setJobsError(messageOf(error, "Could not load the case list."));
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
      setReportLoading(false);
      setTransport("closed");
      return;
    }

    const jobId = activeJobId;
    const controller = new AbortController();
    let cancelled = false;
    let unsubscribe: (() => void) | null = null;
    setReportLoading(true);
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
        setReportLoading(false);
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
        setReportLoading(false);
        setReportError(
          error instanceof ApiError && error.status === 404
            ? "This case no longer exists."
            : messageOf(error, "Could not load the case."),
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

  const changePage = useCallback(
    (next: number) => setPage(Math.min(totalPages, Math.max(1, next))),
    [totalPages],
  );

  const openCase = useCallback(
    (jobId: string) => {
      setMode("audit");
      if (jobId === activeJobId) setReloadToken((token) => token + 1);
      else setActiveJobId(jobId);
      if (!window.matchMedia(DESKTOP_QUERY).matches) setSidebarOpen(false);
    },
    [activeJobId],
  );

  const handleUploaded = useCallback(
    (response: JobUploadResponse) => {
      setUploadOpen(false);
      setNotice(
        response.cached
          ? `Identical bill already audited: opened case ${shortId(response.job_id)}. Tick “Force re-audit” to run it again.`
          : `Case ${shortId(response.job_id)} queued for audit.`,
      );
      setMobileTab("ledger");
      openCase(response.job_id);
      void refreshJobs(true);
    },
    [openCase, refreshJobs],
  );

  /** Queue a server-rendered sample bill; errors propagate to the launching control. */
  const launchSample = useCallback(
    async (preset: SamplePreset) => {
      const response = await createSampleJob(preset);
      const sample = SAMPLE_CASES.find((candidate) => candidate.preset === preset);
      setUploadOpen(false);
      setMobileTab("ledger");
      openCase(response.job_id);
      setNotice(`Sample “${sample?.title ?? preset}” queued as case ${shortId(response.job_id)}.`);
      void refreshJobs(true);
    },
    [openCase, refreshJobs],
  );

  const openUpload = useCallback(() => {
    setPaletteOpen(false);
    setUploadOpen(true);
  }, []);

  const closePalette = useCallback(() => setPaletteOpen(false), []);
  const closeDossier = useCallback(() => setDossierOpen(false), []);

  const retryActive = useCallback(async () => {
    if (!report) return;
    setRetrying(true);
    try {
      const file = await fetchOriginalFile(report.job_id, report.filename);
      const response = await uploadBill(file, {
        force: true,
        admissionDays: report.admission_days,
        currency: report.currency,
      });
      handleUploaded(response);
    } catch (error) {
      setNotice(`Retry failed: ${messageOf(error, "unexpected error")}`);
    } finally {
      setRetrying(false);
    }
  }, [report, handleUploaded]);

  const handleDelete = useCallback(
    async (jobId: string) => {
      try {
        await deleteJob(jobId);
        setNotice(`Case ${shortId(jobId)} deleted.`);
        if (jobId === activeJobId) setActiveJobId(null);
      } catch (error) {
        setNotice(`Delete failed: ${messageOf(error, "unexpected error")}`);
      } finally {
        void refreshJobs(true);
      }
    },
    [activeJobId, refreshJobs],
  );

  // ----------------------------------------------------------------------- keyboard

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setUploadOpen(false);
        setShortcutsOpen(false);
        setPaletteOpen((open) => !open);
        return;
      }
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      // The palette and the dossier own the keyboard (including Esc) while open.
      if (paletteOpen || dossierOpen) return;
      // The quick-reference modal: Esc or ? closes it; nothing reaches the ledger behind it.
      if (shortcutsOpen) {
        if (event.key === "Escape" || event.key === "?") {
          event.preventDefault();
          setShortcutsOpen(false);
        }
        return;
      }
      if (uploadOpen) {
        if (event.key === "Escape") setUploadOpen(false);
        return;
      }
      if (isEditableTarget(event.target)) return;

      switch (event.key) {
        case "?":
          event.preventDefault();
          setShortcutsOpen((open) => !open);
          return;
        case "u":
        case "U":
          event.preventDefault();
          setUploadOpen(true);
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
        case "ArrowUp": {
          const ids = visibleRowsRef.current;
          if (ids.length === 0) return;
          event.preventDefault();
          const step = event.key === "ArrowDown" ? 1 : -1;
          const current = selectedRowId ? ids.indexOf(selectedRowId) : -1;
          const nextIndex =
            current === -1 ? (step > 0 ? 0 : ids.length - 1) : Math.min(ids.length - 1, Math.max(0, current + step));
          const nextId = ids[nextIndex];
          if (nextId) selectRow(nextId);
          return;
        }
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
  }, [
    uploadOpen,
    paletteOpen,
    dossierOpen,
    mode,
    shortcutsOpen,
    completed,
    isDesktop,
    selectedRowId,
    selectRow,
    changePage,
    page,
  ]);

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
    const ledger = (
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
    );
    const drawer = (fill: boolean) => (
      <LineForensicDrawer
        subject={drawerSubject}
        currency={current.currency}
        open={drawerOpen}
        onToggleOpen={() => setDrawerOpen((open) => !open)}
        onClear={() => setSelection(null)}
        fill={fill}
      />
    );

    return (
      <div className="flex h-full min-h-0 flex-col">
        <AuditKpiStrip report={current} rows={rows} onGenerateDossier={() => setDossierOpen(true)} />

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
              className={cn(
                "relative z-10 w-1 shrink-0 cursor-col-resize touch-none bg-line transition-colors hover:bg-zinc-500 focus-visible:bg-zinc-400 focus-visible:outline-none",
                dragging && "bg-zinc-300 hover:bg-zinc-300",
              )}
            >
              <span className="absolute inset-y-0 -right-1.5 -left-1.5" />
            </div>
            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <div className="min-h-0 flex-1">{ledger}</div>
              {drawer(false)}
            </div>
          </div>
        ) : (
          <>
            <div className="flex h-9 shrink-0 border-b border-line bg-panel" role="tablist" aria-label="Workstation view">
              {(
                [
                  ["document", "Document"],
                  ["ledger", `Ledger · ${rows.length}`],
                  ["proof", "Proof"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={mobileTab === key}
                  onClick={() => setMobileTab(key)}
                  className={cn(
                    "num flex-1 border-b-2 text-[12px]",
                    mobileTab === key
                      ? "border-zinc-200 text-zinc-100"
                      : "border-transparent text-zinc-500 hover:text-zinc-300",
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="min-h-0 flex-1">
              {mobileTab === "document" && inspector}
              {mobileTab === "ledger" && ledger}
              {mobileTab === "proof" && drawer(true)}
            </div>
          </>
        )}
      </div>
    );
  };

  const renderMain = () => {
    if (mode === "reference") return <ReferenceScheduleView />;

    if (!activeJobId) {
      return (
        // `my-auto` (not `items-center`) centres when there is room and still lets a tall
        // page scroll from its top when there is not.
        <div className="dot-grid flex h-full justify-center overflow-y-auto p-4 sm:p-8">
          <div className="w-full max-w-2xl sm:my-auto">
            <UploadDropzone onUploaded={handleUploaded} onLaunchSample={launchSample} caseCount={jobs.length} />
            <dl className="mt-6 grid grid-cols-3 gap-px overflow-hidden rounded border border-line bg-line text-[11px]">
              {(
                [
                  ["Extraction", health?.extraction_mode ?? "—"],
                  ["Rule engine", "7 deterministic rules"],
                  ["Precision", "Decimal · HALF_UP"],
                ] as const
              ).map(([term, value]) => (
                <div key={term} className="bg-panel px-3 py-2">
                  <dt className="text-zinc-500">{term}</dt>
                  <dd className="num truncate text-zinc-300" title={value}>
                    {value}
                  </dd>
                </div>
              ))}
            </dl>
          </div>
        </div>
      );
    }

    if (!report) {
      if (reportError) {
        return (
          <div className="flex h-full items-center justify-center p-6">
            <div className="w-full max-w-md rounded-md border border-line bg-panel p-4">
              <div className="mb-1 text-[11px] font-medium tracking-[0.12em] text-warning">CASE UNAVAILABLE</div>
              <p className="text-[12px] text-zinc-300">{reportError}</p>
              <div className="mt-3 flex gap-2">
                <button
                  type="button"
                  onClick={() => setReloadToken((token) => token + 1)}
                  className="flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12px] text-zinc-300 hover:bg-hover"
                >
                  <RotateCcw size={13} /> Retry
                </button>
                <button
                  type="button"
                  onClick={() => setActiveJobId(null)}
                  className="flex h-8 items-center gap-1.5 rounded border border-line px-3 text-[12px] text-zinc-400 hover:bg-hover"
                >
                  <X size={13} /> Close case
                </button>
              </div>
            </div>
          </div>
        );
      }
      return (
        <div className="flex h-full items-center justify-center gap-2 text-[12px] text-zinc-500">
          <LoaderCircle size={14} className="animate-spin" /> Loading case…
        </div>
      );
    }

    if (report.status !== "COMPLETED") {
      const status = live?.status ?? report.status;
      const stage = live?.current_stage ?? report.current_stage;
      return (
        <PipelineTelemetry
          jobId={report.job_id}
          filename={report.filename}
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
          onUploadNew={() => setUploadOpen(true)}
          onDelete={() => void handleDelete(report.job_id)}
        />
      );
    }

    return renderWorkstation(report);
  };

  const liveTransport = report && !isTerminal(report.status) ? transport : null;

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-canvas">
      <TopCommandBar
        mode={mode}
        onModeChange={setMode}
        onOpenPalette={() => setPaletteOpen(true)}
        report={report}
        liveStatus={live?.status ?? null}
        sidebarOpen={sidebarOpen}
        onToggleSidebar={() => setSidebarOpen((open) => !open)}
        onUpload={openUpload}
        shortcutsOpen={shortcutsOpen}
        onToggleShortcuts={() => setShortcutsOpen((open) => !open)}
      />

      <div className="relative flex min-h-0 flex-1">
        <CaseSidebar
          jobs={jobs}
          loading={jobsLoading}
          error={jobsError}
          activeJobId={activeJobId}
          open={sidebarOpen}
          onSelect={openCase}
          onDelete={handleDelete}
          onRefresh={() => void refreshJobs()}
        />
        {sidebarOpen && !isDesktop && (
          <div className="absolute inset-0 z-30 bg-black/60" onClick={() => setSidebarOpen(false)} aria-hidden="true" />
        )}
        <main className="flex min-w-0 flex-1 flex-col">{renderMain()}</main>
      </div>

      {/* Status bar */}
      <footer className="flex h-6 shrink-0 items-center gap-4 border-t border-line bg-panel px-3 text-[10.5px] text-zinc-500">
        <span className="min-w-0 flex-1 truncate" role="status" aria-live="polite">
          {notice ?? (healthDown ? "Backend degraded: check the API, PostgreSQL and Redis." : "Ready")}
        </span>
        {liveTransport && (
          <span className="num hidden text-zinc-400 sm:inline">
            {liveTransport === "sse" ? "SSE live" : liveTransport === "polling" ? "polling 1.5s" : liveTransport}
          </span>
        )}
        <span className="hidden items-center gap-3 md:flex">
          {(
            [
              ["API", health !== null || !healthDown],
              ["DB", health?.database ?? !healthDown],
              ["Redis", health?.redis ?? !healthDown],
            ] as const
          ).map(([label, ok]) => (
            <span key={label} className="flex items-center gap-1">
              <span className={cn("size-1.5 rounded-full", ok ? "bg-zinc-400" : "bg-warning")} />
              {label}
            </span>
          ))}
        </span>
        <span className="num hidden lg:inline">{health?.extraction_mode ?? "—"}</span>
        <span className="num hidden text-zinc-600 lg:inline">v{health?.version ?? "—"}</span>
      </footer>

      {paletteOpen && (
        <CommandPalette
          onClose={closePalette}
          jobs={jobs}
          activeJobId={activeJobId}
          mode={mode}
          onOpenCase={openCase}
          onLaunchSample={launchSample}
          onModeChange={setMode}
          onNewAudit={openUpload}
        />
      )}

      {dossierOpen && report?.status === "COMPLETED" && mode === "audit" && (
        <DisputeDossierDrawer
          report={report}
          onClose={closeDossier}
          polishAvailable={health?.extraction_mode.startsWith("claude:") ?? false}
        />
      )}

      {uploadOpen && (
        <div
          className="fixed inset-0 z-50 flex items-start justify-center bg-black/70 p-4 pt-[10vh]"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) setUploadOpen(false);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="upload-dialog-title"
            className="w-full max-w-lg rounded-md border border-line bg-panel shadow-[0_16px_48px_rgba(0,0,0,0.6)]"
          >
            <div className="flex h-10 items-center justify-between border-b border-line px-3">
              <span id="upload-dialog-title" className="text-[11px] font-medium tracking-[0.12em] text-zinc-400">
                NEW AUDIT CASE
              </span>
              <button
                type="button"
                onClick={() => setUploadOpen(false)}
                className="rounded p-1 text-zinc-500 hover:bg-hover hover:text-zinc-200"
                aria-label="Close upload dialog"
              >
                <X size={14} />
              </button>
            </div>
            <div className="p-3">
              <UploadDropzone variant="dialog" onUploaded={handleUploaded} onCancel={() => setUploadOpen(false)} />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
