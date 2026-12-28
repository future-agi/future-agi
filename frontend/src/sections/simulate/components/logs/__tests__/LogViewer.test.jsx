import React from "react";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import {
  LOG_KEPT_DAYS,
  LogExcerpt,
  LogViewer,
  LogsDrawer,
  errorExcerptOf,
  errorTurnsOf,
  firstErrorOf,
  formatClock,
  formatSpan,
  logText,
  shareOf,
  stepEndedOnWarning,
  summaryOf,
  triggerTextDownload,
  useLogClock,
} from "../index";
import {
  SANDBOX_LOG_POLL_MS,
  downloadSandboxLog,
  mapSandboxLog,
  mergeSandboxLogPages,
  resolveSandboxLogParams,
  shouldPollSandboxLog,
  useRunSandboxLogs,
} from "src/api/simulate-environments/sandboxLogs";

const mockCopyToClipboard = vi.fn(() => Promise.resolve(true));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: (...args) => mockCopyToClipboard(...args),
}));

const BASE_START = Date.UTC(2026, 10, 28, 10, 0, 0);

function makeSampleLog(overrides = {}) {
  return {
    kind: "run",
    scope: "run",
    title: "Run sandbox log",
    available: true,
    unavailableReason: null,
    live: false,
    outcome: "failed",
    sandbox: {
      id: "sbx_abc1234567",
      cpu: 2,
      memoryGb: 4,
      diskGb: 10,
      startedAt: BASE_START,
      endedAt: BASE_START + 95000,
      cleanedAt: BASE_START + 99000,
      exitCode: 1,
      keptDays: 30,
    },
    steps: [
      {
        id: "boot",
        label: "Start sandbox",
        status: "done",
        startMs: 0,
        ms: 5000,
        lines: [
          {
            id: "boot-1",
            t: 1000,
            level: "info",
            source: "system",
            text: "$ boot e2b",
          },
          {
            id: "boot-2",
            t: 4000,
            level: "info",
            source: "system",
            text: "Sandbox ready",
          },
        ],
      },
      {
        id: "run",
        label: "Run trials",
        status: "failed",
        startMs: 5000,
        ms: 85000,
        lines: [
          {
            id: "run-1",
            t: 10000,
            level: "info",
            source: "world",
            world: "billing",
            text: "Starting trial 1",
          },
          {
            id: "run-2",
            t: 20000,
            level: "warn",
            source: "agent",
            text: "Retrying tool lookup",
          },
          {
            id: "run-3",
            t: 30000,
            level: "error",
            source: "agent",
            text: "Traceback (most recent call last):",
            turn: 2,
          },
          {
            id: "run-4",
            t: 30100,
            level: "error",
            source: "agent",
            text: "KeyError: 'amount'",
            turn: 2,
          },
          {
            id: "run-5",
            t: 40000,
            level: "info",
            source: "system",
            text: "Trial 1 ended",
          },
        ],
      },
      {
        id: "cleanup",
        label: "Clean up",
        status: "done",
        startMs: 90000,
        ms: 5000,
        lines: [
          {
            id: "cleanup-1",
            t: 92000,
            level: "info",
            source: "system",
            text: "Sandbox removed",
          },
        ],
      },
    ],
    ...overrides,
  };
}

describe("sandboxLogUtils", () => {
  it("formats clock, span, and share cleanly", () => {
    expect(formatClock(null)).toBe("");
    expect(formatClock(BASE_START)).toMatch(/^\d{2}:\d{2}:\d{2}$/);
    expect(formatSpan(null)).toBe("");
    expect(formatSpan(4200)).toBe("4s");
    expect(formatSpan(65000)).toBe("1m 05s");
    expect(formatSpan(120000)).toBe("2m 00s");
    expect(shareOf(50, 10000)).toBe("<1%");
    expect(shareOf(85000, 95000)).toBe("89%");
    expect(shareOf(100, 0)).toBe("<1%");
  });

  it("summarizes steps per Vel's error, closing-warning, and info rules", () => {
    const log = makeSampleLog();
    // Consecutive error lines -> last line of the FIRST error run.
    expect(summaryOf(log.steps[1])).toBe("KeyError: 'amount'");

    // Step ending on a warning (ignoring trailing debug) -> warning text.
    const warnEndStep = {
      id: "cand-0",
      status: "done",
      lines: [
        { id: "1", level: "info", text: "$ pytest -q" },
        { id: "2", level: "warn", text: "Not kept: regressed billing" },
        { id: "3", level: "debug", text: "flush telemetry" },
      ],
    };
    expect(summaryOf(warnEndStep)).toBe("Not kept: regressed billing");
    expect(stepEndedOnWarning(warnEndStep)).toBe(true);

    // Warning mid-step followed by info -> info line wins, NOT ended on warning.
    const midWarnStep = {
      id: "mid",
      status: "done",
      lines: [
        { id: "1", level: "warn", text: "Transient retry" },
        { id: "2", level: "info", text: "$ Scored 92%" },
      ],
    };
    expect(summaryOf(midWarnStep)).toBe("Scored 92%");
    expect(stepEndedOnWarning(midWarnStep)).toBe(false);

    // Empty lines fall back to backend summary, and status === "warning" flags warning.
    const backendStep = {
      id: "empty",
      status: "warning",
      summary: "Candidate not kept",
      lines: [],
    };
    expect(summaryOf(backendStep)).toBe("Candidate not kept");
    expect(stepEndedOnWarning(backendStep)).toBe(true);

    // Error step never reads as endedOnWarning.
    expect(stepEndedOnWarning(log.steps[1])).toBe(false);
  });

  it("extracts firstErrorOf, errorExcerptOf, and errorTurnsOf", () => {
    const log = makeSampleLog({
      turnErrorMarkers: { 1: "preset-line" },
    });
    const first = firstErrorOf(log);
    expect(first?.step.id).toBe("run");
    expect(first?.line.id).toBe("run-3");

    const excerpt = errorExcerptOf(log, 1, 1);
    expect(excerpt?.step.id).toBe("run");
    expect(excerpt?.lines.map((l) => l.id)).toEqual([
      "run-3",
      "run-4",
      "run-5",
    ]);

    expect(errorTurnsOf(log)).toEqual({
      1: "preset-line",
      2: "run-3",
    });

    // A multi-line traceback anchors on the last consecutive error line so the
    // exception line at the bottom stays inside the excerpt.
    const tracebackLog = {
      steps: [
        {
          id: "run",
          label: "Run trials",
          lines: [
            { id: "tb-0", level: "info", text: "Starting" },
            { id: "tb-1", level: "error", text: "Traceback (most recent call last):" },
            { id: "tb-2", level: "error", text: "  File a.py, line 1" },
            { id: "tb-3", level: "error", text: "  File b.py, line 2" },
            { id: "tb-4", level: "error", text: "  File c.py, line 3" },
            { id: "tb-5", level: "error", text: "  File d.py, line 4" },
            { id: "tb-6", level: "error", text: "KeyError: 'boom'" },
          ],
        },
      ],
    };
    const tbExcerpt = errorExcerptOf(tracebackLog, 3, 1);
    expect(tbExcerpt?.lines.map((l) => l.id)).toEqual([
      "tb-3",
      "tb-4",
      "tb-5",
      "tb-6",
    ]);

    expect(firstErrorOf({ steps: [] })).toBeNull();
    expect(errorExcerptOf({ steps: [] })).toBeNull();
  });

  it("shows the final validation exception instead of a database cleanup log", () => {
    const log = {
      kind: "build",
      outcome: "failed",
      steps: [
        {
          id: "postgres",
          label: "managed-world-db.log",
          lines: [{ level: "error", text: "database system is shut down" }],
        },
        {
          id: "raw",
          label: "Raw sandbox log",
          lines: [
            {
              level: "error",
              text: "RuntimeValidationError: first attempt failed",
            },
            { level: "info", text: "runtime repair: attempt completed" },
            {
              level: "error",
              text: "RuntimeValidationError: AttributeError: 'NoneType' object has no attribute 'model'",
            },
          ],
        },
      ],
    };
    const excerpt = errorExcerptOf(log, 0, 0);
    expect(excerpt.step.id).toBe("raw");
    expect(excerpt.lines).toHaveLength(1);
    expect(excerpt.lines[0].text).toContain("NoneType");
    expect(firstErrorOf(log).step.id).toBe("postgres");
    expect(errorExcerptOf({ ...log, kind: "trial" }).step.id).toBe("postgres");
    expect(errorExcerptOf({ ...log, outcome: "completed" }).step.id).toBe(
      "postgres",
    );
  });

  it("exports plain text via logText and defers blob URL cleanup in triggerTextDownload", () => {
    vi.useFakeTimers();
    const log = makeSampleLog();
    const text = logText(log);
    expect(text).toContain("## Start sandbox (done)");
    expect(text).toContain(
      "2026-11-28T10:00:01.000Z INFO  [system] $ boot e2b",
    );
    expect(text).toContain(
      "2026-11-28T10:00:30.100Z ERROR [agent] KeyError: 'amount'",
    );

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn(() => "blob:sandbox-log");
    const revokeObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    try {
      triggerTextDownload(text, "sbx-run.log");
      expect(createObjectURL).toHaveBeenCalledTimes(1);
      expect(clickSpy).toHaveBeenCalledTimes(1);
      expect(revokeObjectURL).not.toHaveBeenCalled();

      vi.advanceTimersByTime(1000);
      expect(revokeObjectURL).toHaveBeenCalledWith("blob:sandbox-log");
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
      clickSpy.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe("endpoints.sandboxLogs contract coverage", () => {
  it("resolves all 7 sandbox log endpoints directly through apiPath without mocking", () => {
    expect(endpoints.sandboxLogs.job("job-1")).toBe(
      "/simulate/api/harness-jobs/job-1/logs/",
    );
    expect(endpoints.sandboxLogs.environment("env-1")).toBe(
      "/simulate/api/harness-environments/env-1/logs/",
    );
    expect(endpoints.sandboxLogs.run("exec-1")).toBe(
      "/simulate/v3/test-executions/exec-1/sandbox-logs/",
    );
    expect(endpoints.sandboxLogs.trial("call-1")).toBe(
      "/simulate/v3/call-executions/call-1/sandbox-logs/",
    );
    expect(endpoints.sandboxLogs.scan("scan-1")).toBe(
      "/simulate/agents/scan/scan-1/logs/",
    );
    expect(endpoints.sandboxLogs.agentVersion("agent-1", "ver-1")).toBe(
      "/simulate/agent-definitions/agent-1/versions/ver-1/logs/",
    );
    expect(endpoints.sandboxLogs.fixRun("fix-1")).toBe(
      "/simulate/api/agent-fix-runs/fix-1/logs/",
    );
  });
});

describe("mapSandboxLog and downloadSandboxLog", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("normalizes canonical backend snake_case JSON into the frontend log model", () => {
    const mapped = mapSandboxLog({
      sandbox_id: "sbx_999",
      scope: "epoch",
      title: "Improvement engine",
      available: true,
      unavailable_reason: null,
      live: false,
      outcome: "passed",
      status_line: "Exited 0",
      exit_code: 0,
      cpu: 4,
      memory_gb: 8,
      disk_gb: 20,
      kept_days: 30,
      started_at: "2026-11-28T10:00:00Z",
      finished_at: "2026-11-28T10:00:15Z",
      cleaned_at: "2026-11-28T10:00:19Z",
      total_duration_ms: 15000,
      slowest_step_id: "cand-0",
      truncated: true,
      total_entries: 500,
      returned_entries: 200,
      turn_error_markers: { 3: "line-3" },
      span: { start_ms: 0, end_ms: 15000, world: "w1", err_turn: null },
      trial_spans: {
        "trial-1": { start_ms: 1000, end_ms: 5000, world: "w1", err_turn: 2 },
      },
      steps: [
        {
          id: "cand-0",
          name: "Try candidate 1",
          status: "warning",
          summary: "Not kept",
          start_ms: 0,
          duration_ms: 15000,
          duration_share_pct: 100,
          error_count: 0,
          warning_count: 1,
          entries: [
            {
              id: "line-1",
              ts_ms: 2000,
              ts: "2026-11-28T10:00:02Z",
              level: "warning",
              source: "agent",
              message: "Not kept: score dropped",
              trial_key: "trial-1",
              turn_index: 3,
            },
          ],
        },
      ],
    });

    expect(mapped.kind).toBe("engine");
    expect(mapped.scope).toBe("epoch");
    expect(mapped.sandbox.id).toBe("sbx_999");
    expect(mapped.sandbox.memoryGb).toBe(8);
    expect(mapped.sandbox.keptDays).toBe(LOG_KEPT_DAYS);
    expect(mapped.sandbox.startedAt).toBe(Date.UTC(2026, 10, 28, 10, 0, 0));
    expect(mapped.sandbox.endedAt).toBe(Date.UTC(2026, 10, 28, 10, 0, 15));
    expect(mapped.sandbox.cleanedAt).toBe(Date.UTC(2026, 10, 28, 10, 0, 19));
    expect(mapped.totalDurationMs).toBe(15000);
    expect(mapped.truncated).toBe(true);
    expect(mapped.totalEntries).toBe(500);
    expect(mapped.returnedEntries).toBe(200);
    expect(mapped.turnErrorMarkers).toEqual({ 3: "line-3" });
    expect(mapped.span).toMatchObject({
      startMs: 0,
      endMs: 15000,
      world: "w1",
      errTurn: null,
    });
    expect(mapped.trialSpans["trial-1"]).toMatchObject({
      startMs: 1000,
      endMs: 5000,
      world: "w1",
      errTurn: 2,
    });
    expect(mapped.slowestStepId).toBe("cand-0");
    expect(mapped.steps[0].label).toBe("Try candidate 1");
    expect(mapped.steps[0].lines[0]).toMatchObject({
      id: "line-1",
      t: 2000,
      level: "warn",
      source: "agent",
      text: "Not kept: score dropped",
      trialKey: "trial-1",
      turn: 3,
    });

    const connectMapped = mapSandboxLog({ scope: "connect", steps: [] });
    expect(connectMapped.kind).toBe("check");
  });

  it("polls at 5s while live, backs off on transient error, and stops on terminal states", () => {
    expect(SANDBOX_LOG_POLL_MS).toBe(5000);
    expect(shouldPollSandboxLog(null, true, "pending")).toBe(5000);
    expect(shouldPollSandboxLog(null, false, "pending")).toBe(false);
    expect(
      shouldPollSandboxLog(
        { live: true, outcome: "running" },
        false,
        "success",
      ),
    ).toBe(5000);
    expect(
      shouldPollSandboxLog(
        { live: false, outcome: "running" },
        true,
        "success",
      ),
    ).toBe(false);
    expect(
      shouldPollSandboxLog({ live: true, outcome: "passed" }, true, "success"),
    ).toBe(false);
    expect(
      shouldPollSandboxLog({ live: true, outcome: "failed" }, true, "success"),
    ).toBe(false);
    expect(
      shouldPollSandboxLog({ live: true, outcome: "warning" }, true, "success"),
    ).toBe(false);
    expect(
      shouldPollSandboxLog({ live: true, outcome: "stopped" }, true, "success"),
    ).toBe(false);

    // Transient error while live backs off (10s -> 15s) instead of stopping permanently.
    expect(
      shouldPollSandboxLog(
        { live: true, outcome: "running" },
        true,
        "error",
        1,
      ),
    ).toBe(10000);
    expect(
      shouldPollSandboxLog(
        { live: true, outcome: "running" },
        true,
        "error",
        2,
      ),
    ).toBe(15000);
    expect(
      shouldPollSandboxLog(
        { live: true, outcome: "running" },
        true,
        "error",
        4,
      ),
    ).toBe(15000);
    expect(shouldPollSandboxLog(null, true, "error", 1)).toBe(10000);
    expect(shouldPollSandboxLog(null, true, "error", 2)).toBe(15000);
    expect(shouldPollSandboxLog(null, false, "error", 1)).toBe(false);
    expect(
      shouldPollSandboxLog(
        { live: false, outcome: "passed" },
        true,
        "error",
        1,
      ),
    ).toBe(false);
  });

  it("renders useRunSandboxLogs cleanly without a QueryClientProvider", () => {
    const { result } = renderHook(() =>
      useRunSandboxLogs("exec-no-provider", { enabled: true, live: true }),
    );
    expect(result.current.data).toBeUndefined();
    expect(result.current.hasMore).toBe(false);
    expect(result.current.loadingMore).toBe(false);
  });

  it("opts live sandbox log fetches into tail=1 while preserving explicit overrides and completed forward windows", async () => {
    expect(resolveSandboxLogParams({}, true)).toEqual({ tail: 1 });
    expect(resolveSandboxLogParams({ level: "error" }, true)).toEqual({
      level: "error",
      tail: 1,
    });
    expect(resolveSandboxLogParams({}, false)).toEqual({});
    expect(resolveSandboxLogParams({ tail: 0 }, true)).toEqual({ tail: 0 });
    expect(resolveSandboxLogParams({ cursor: 2000 }, true)).toEqual({
      cursor: 2000,
    });
    expect(resolveSandboxLogParams({ after_sequence: 500 }, true)).toEqual({
      after_sequence: 500,
    });
    expect(resolveSandboxLogParams({ before_sequence: 500 }, true)).toEqual({
      before_sequence: 500,
    });

    const getSpy = vi.spyOn(axios, "get").mockResolvedValue({
      data: {
        scope: "run",
        available: true,
        live: true,
        outcome: "running",
        steps: [],
      },
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    const { rerender, unmount } = renderHook(
      ({ live }) => useRunSandboxLogs("exec-live-tail", { enabled: true, live }),
      { initialProps: { live: true }, wrapper },
    );

    try {
      await waitFor(() => {
        expect(getSpy).toHaveBeenCalledWith(
          endpoints.sandboxLogs.run("exec-live-tail"),
          { params: { tail: 1 }, signal: expect.any(AbortSignal) },
        );
      });

      getSpy.mockClear();
      rerender({ live: false });

      await waitFor(() => {
        expect(getSpy).toHaveBeenCalledWith(
          endpoints.sandboxLogs.run("exec-live-tail"),
          { params: {}, signal: expect.any(AbortSignal) },
        );
      });
    } finally {
      unmount();
      queryClient.clear();
      getSpy.mockRestore();
    }
  });

  it("merges paginated sandbox log pages and clears truncated on the final page", () => {
    const page1 = makeSampleLog({
      truncated: true,
      returnedEntries: 2,
      totalEntries: 4,
      nextCursor: "cursor-2",
      steps: [
        {
          id: "run",
          label: "Run trials",
          status: "done",
          lines: [
            {
              id: "l-1",
              t: 1000,
              level: "info",
              source: "system",
              text: "Line 1",
            },
            {
              id: "l-2",
              t: 2000,
              level: "info",
              source: "system",
              text: "Line 2",
            },
          ],
        },
      ],
    });
    const page2 = makeSampleLog({
      truncated: false,
      returnedEntries: 2,
      totalEntries: 4,
      nextCursor: null,
      steps: [
        {
          id: "run",
          label: "Run trials",
          status: "done",
          lines: [
            {
              id: "l-3",
              t: 3000,
              level: "info",
              source: "system",
              text: "Line 3",
            },
          ],
        },
        {
          id: "cleanup",
          label: "Clean up",
          status: "done",
          lines: [
            {
              id: "l-4",
              t: 4000,
              level: "info",
              source: "system",
              text: "Line 4",
            },
          ],
        },
      ],
    });

    const merged = mergeSandboxLogPages(page1, [page2]);
    expect(merged.steps).toHaveLength(2);
    expect(merged.steps[0].lines.map((l) => l.id)).toEqual([
      "l-1",
      "l-2",
      "l-3",
    ]);
    expect(merged.steps[1].lines.map((l) => l.id)).toEqual(["l-4"]);
    expect(merged.returnedEntries).toBe(4);
    expect(merged.totalEntries).toBe(4);
    expect(merged.nextCursor).toBeNull();
    expect(merged.truncated).toBe(false);
  });

  it("fetches backend text download when truncated, else downloads client text", async () => {
    vi.useFakeTimers();
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn(() => "blob:dl");
    const revokeObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    const getSpy = vi
      .spyOn(axios, "get")
      .mockResolvedValue({ data: "## Full server log\nline 1" });

    try {
      const truncatedLog = makeSampleLog({ truncated: true });
      await downloadSandboxLog("/simulate/api/logs/1/", truncatedLog);
      expect(getSpy).toHaveBeenCalledWith("/simulate/api/logs/1/", {
        params: { download: "text" },
        responseType: "text",
      });

      getSpy.mockClear();
      const fullLog = makeSampleLog({ truncated: false });
      await downloadSandboxLog("/simulate/api/logs/1/", fullLog);
      expect(getSpy).not.toHaveBeenCalled();
      expect(clickSpy).toHaveBeenCalledTimes(2);
      expect(createObjectURL).toHaveBeenCalledTimes(2);
      vi.advanceTimersByTime(1000);
      expect(revokeObjectURL).toHaveBeenCalledTimes(2);
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
      clickSpy.mockRestore();
      getSpy.mockRestore();
    }
  });
});

describe("LogViewer", () => {
  beforeEach(() => {
    mockCopyToClipboard.mockClear();
  });

  it("renders loading, error, and friendly unavailable states without leaking raw codes", () => {
    const { rerender } = render(<LogViewer log={null} loading />);
    expect(screen.getByTestId("log-viewer-loading")).toHaveAttribute(
      "aria-busy",
      "true",
    );
    expect(screen.getByPlaceholderText("Search the log")).toBeDisabled();

    const onRetry = vi.fn();
    rerender(
      <LogViewer
        log={null}
        error={new Error("Internal stack trace")}
        onRetry={onRetry}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't load the sandbox logs.",
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent("Internal");
    const failed = (retrying) => (
      <LogViewer
        log={null}
        error={new Error("Internal stack trace")}
        onRetry={onRetry}
        retrying={retrying}
      />
    );
    const tryAgain = () => screen.getByRole("button", { name: "Try again" });
    // A background poll doesn't spin the button; its own click does, until it ends.
    rerender(failed(true));
    expect(tryAgain()).toBeEnabled();
    fireEvent.click(tryAgain());
    expect(onRetry).toHaveBeenCalled();
    expect(tryAgain()).toBeDisabled();
    rerender(failed(false));
    expect(tryAgain()).toBeEnabled();

    rerender(
      <LogViewer
        log={null}
        error={{ statusCode: 404 }}
        emptyText="This run hasn't started a sandbox yet."
        onRetry={onRetry}
      />,
    );
    expect(
      screen.getByText("This run hasn't started a sandbox yet."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();

    rerender(<LogViewer log={null} />);
    expect(screen.getByText("No log for this yet.")).toBeInTheDocument();

    rerender(
      <LogViewer
        log={{ available: false, steps: [] }}
        emptyText="Build has not started."
      />,
    );
    expect(screen.getByText("Build has not started.")).toBeInTheDocument();

    rerender(
      <LogViewer
        log={{ available: false, unavailableReason: "expired", steps: [] }}
        emptyText="Build has not started."
      />,
    );
    expect(screen.getByText("Sandbox logs have expired.")).toBeInTheDocument();

    rerender(
      <LogViewer
        log={{
          available: false,
          unavailableReason: "unknown_backend_code",
          steps: [],
        }}
        emptyText="Build has not started."
      />,
    );
    expect(screen.getByText("Build has not started.")).toBeInTheDocument();
    expect(screen.queryByText("unknown_backend_code")).not.toBeInTheDocument();
  });

  it("renders SandboxLine facts, outcome, copy button, auto-opened failed step, and counts", async () => {
    const log = makeSampleLog();
    render(<LogViewer log={log} />);

    expect(screen.getByText("Exit 1")).toBeInTheDocument();
    expect(screen.getByText(/1m 35s/)).toBeInTheDocument();
    expect(screen.getByText(/2 CPU · 4 GB/)).toBeInTheDocument();
    expect(screen.queryByText("sbx_abc1234567")).not.toBeInTheDocument();

    // Failed step auto-opens and shows its lines; consecutive error lines count as 1 error.
    expect(document.querySelector('[data-line-id="run-4"]')).toHaveTextContent(
      "KeyError: 'amount'",
    );
    expect(screen.getByText("1 error")).toBeInTheDocument();
    expect(screen.getByText("1 warning")).toBeInTheDocument();

    // Closed step shows its one-line summary.
    expect(screen.getByText("Sandbox ready")).toBeInTheDocument();

    // Copy debug details button copies the sandbox ID for support without rendering it.
    fireEvent.click(screen.getByRole("button", { name: "Copy debug details" }));
    await waitFor(() => {
      expect(mockCopyToClipboard).toHaveBeenCalledWith("sbx_abc1234567");
    });
  });

  it("supports search, source toggle, First error jump, and custom onDownload", () => {
    const log = makeSampleLog({
      truncated: true,
      returnedEntries: 7,
      totalEntries: 120,
    });
    const onDownload = vi.fn();
    render(<LogViewer log={log} onDownload={onDownload} />);

    // Truncation banner visible with honest download limit copy.
    expect(
      screen.getByText(
        "Showing 7 of 120 lines. Load more or download (up to 4 MiB / 50k lines).",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download" })).toHaveAttribute(
      "title",
      "Kept 30 days · up to 4 MiB / 50k lines · secrets are hidden",
    );

    // Search auto-expands matching step and hides non-matching ones.
    const searchInput = screen.getByPlaceholderText("Search the log");
    fireEvent.change(searchInput, { target: { value: "boot e2b" } });
    expect(screen.getByText("$ boot e2b")).toBeInTheDocument();
    expect(screen.queryByText("Run trials")).not.toBeInTheDocument();
    // The search opens the step once; its own toggle still closes it.
    const [matched] = screen.getAllByRole("button", { expanded: true });
    fireEvent.click(matched);
    expect(matched).toHaveAttribute("aria-expanded", "false");

    // Non-matching search displays "No lines match."
    fireEvent.change(searchInput, { target: { value: "does-not-exist" } });
    expect(screen.getByText("No lines match.")).toBeInTheDocument();

    // Clicking "First error" clears search, expands error step, and highlights first error line.
    fireEvent.click(screen.getByRole("button", { name: "First error" }));
    expect(searchInput).toHaveValue("");
    const highlighted = document.querySelector('[data-line-id="run-3"]');
    expect(highlighted).toHaveAttribute("data-highlighted", "true");

    // Source ToggleButtonGroup filters to "Your agent".
    fireEvent.click(screen.getByRole("button", { name: "Your agent" }));
    expect(screen.getByText("Retrying tool lookup")).toBeInTheDocument();
    expect(screen.queryByText("Starting trial 1")).not.toBeInTheDocument();

    // Download calls custom handler.
    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    expect(onDownload).toHaveBeenCalledWith(log);
  });

  it("renders compact mode with icon buttons and hides facts when hideFacts is set", () => {
    const log = makeSampleLog({
      live: true,
      sandbox: {
        ...makeSampleLog().sandbox,
        endedAt: null,
        cleanedAt: null,
        exitCode: null,
      },
      steps: [
        {
          id: "run",
          label: "Run trials",
          status: "running",
          startMs: 0,
          ms: 5000,
          lines: [
            {
              id: "r-1",
              t: 1000,
              level: "info",
              source: "agent",
              text: "Working...",
            },
          ],
        },
      ],
    });

    render(<LogViewer log={log} compact hideFacts />);

    expect(screen.queryByText("sbx_abc1234567")).not.toBeInTheDocument();
    expect(screen.getByText("waiting for output…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "First error" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Download" }),
    ).toBeInTheDocument();
    // Compact mode renders a Select for source rather than ToggleButtonGroup.
    expect(screen.getByLabelText("Log source filter")).toBeInTheDocument();
  });

  it("renders warning step outcome and stopped sandbox status cleanly", () => {
    const log = makeSampleLog({
      outcome: "stopped",
      sandbox: {
        id: "sbx_stopped",
        cpu: 2,
        memoryGb: 4,
        startedAt: BASE_START,
        endedAt: BASE_START + 10000,
        cleanedAt: BASE_START + 12000,
        exitCode: null,
        keptDays: 30,
      },
      steps: [
        {
          id: "cand-0",
          label: "Try candidate 1",
          status: "done",
          startMs: 0,
          ms: 10000,
          lines: [
            {
              id: "c-1",
              t: 1000,
              level: "warn",
              source: "system",
              text: "Not kept: failed safety check",
            },
          ],
        },
        {
          id: "cleanup",
          label: "Clean up",
          status: "done",
          startMs: 10000,
          ms: 1000,
          lines: [
            {
              id: "cl-1",
              t: 10500,
              level: "info",
              source: "system",
              text: "Sandbox removed",
            },
          ],
        },
      ],
    });

    render(<LogViewer log={log} />);
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    expect(
      screen.getByText("Not kept: failed safety check"),
    ).toBeInTheDocument();
    expect(screen.getByText("1 warning")).toBeInTheDocument();
    expect(
      document.querySelector('[data-step-icon="warning"]'),
    ).toBeInTheDocument();
  });

  it("omits unknown/null sandbox facts and step durations honestly", () => {
    const partialLog = {
      kind: "build",
      scope: "build",
      title: "Build log",
      available: true,
      live: false,
      outcome: "passed",
      sandbox: {
        id: "",
        cpu: null,
        memoryGb: null,
        diskGb: null,
        startedAt: BASE_START,
        endedAt: null,
        cleanedAt: null,
        exitCode: 0,
        keptDays: 30,
      },
      steps: [
        {
          id: "raw",
          label: "Raw sandbox log",
          status: "done",
          startMs: 0,
          ms: null,
          lines: [
            {
              id: "raw-1",
              t: null,
              ts: null,
              level: "info",
              source: "system",
              text: "Finished build",
            },
          ],
        },
      ],
    };

    render(<LogViewer log={partialLog} />);
    expect(screen.getByText("Exited 0")).toBeInTheDocument();
    expect(screen.queryByText(/null CPU/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/→ now/)).not.toBeInTheDocument();
    expect(screen.queryByText("0s")).not.toBeInTheDocument();
    expect(screen.queryByText("Sandbox")).not.toBeInTheDocument();
    expect(screen.getByText("--:--:--")).toBeInTheDocument();
  });

  it("shows waiting for output when live with zero steps, prefers backend counts when unfiltered, and surfaces download errors", async () => {
    const liveEmpty = makeSampleLog({ live: true, steps: [] });
    const { rerender } = render(<LogViewer log={liveEmpty} />);
    expect(screen.getByText("waiting for output…")).toBeInTheDocument();

    const truncatedCounts = makeSampleLog({
      truncated: true,
      steps: [
        {
          id: "run",
          label: "Run trials",
          status: "failed",
          ms: 5000,
          errorCount: 7,
          warningCount: 3,
          lines: [
            {
              id: "r-1",
              t: 1000,
              level: "error",
              source: "agent",
              text: "Boom",
            },
          ],
        },
      ],
    });
    const onDownload = vi.fn().mockRejectedValue(new Error("Network failure"));
    rerender(<LogViewer log={truncatedCounts} onDownload={onDownload} />);
    expect(screen.getByText("7 errors")).toBeInTheDocument();
    expect(screen.getByText("3 warnings")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Could not download the log. Try again.",
      );
    });
  });

  it("shows non-blocking retry status banner when error occurs with stale log data", () => {
    const log = makeSampleLog({ live: true });
    render(
      <LogViewer log={log} error={new Error("503 Service Unavailable")} />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Could not refresh — retrying.",
    );
    expect(screen.getByText("Run trials")).toBeInTheDocument();
  });

  it("renders Load more button when nextCursor and onLoadMore are provided", () => {
    const onLoadMore = vi.fn();
    const paginatedLog = makeSampleLog({
      truncated: true,
      returnedEntries: 7,
      totalEntries: 120,
      nextCursor: "cursor-2",
    });
    const { rerender } = render(
      <LogViewer log={paginatedLog} onLoadMore={onLoadMore} />,
    );
    const loadMoreBtn = screen.getByRole("button", { name: "Load more" });
    expect(loadMoreBtn).toBeEnabled();
    fireEvent.click(loadMoreBtn);
    expect(onLoadMore).toHaveBeenCalledTimes(1);

    rerender(
      <LogViewer log={paginatedLog} onLoadMore={onLoadMore} loadingMore />,
    );
    const loadingBtn = screen.getByRole("button", { name: "Loading…" });
    expect(loadingBtn).toBeDisabled();

    rerender(
      <LogViewer
        log={makeSampleLog({ nextCursor: null })}
        onLoadMore={onLoadMore}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Load more" }),
    ).not.toBeInTheDocument();
  });

  it("loads a step's lines from later pages when the reader opens it", () => {
    const onLoadMore = vi.fn();
    const base = makeSampleLog();
    const world = (lines) => ({
      id: "world",
      label: "Build world",
      status: "done",
      startMs: 0,
      ms: 1000,
      lines,
    });
    const page = (cursor, lines) =>
      makeSampleLog({
        nextCursor: cursor,
        steps: [...base.steps, world(lines)],
      });
    const { rerender } = render(
      <LogViewer log={page("c2", [])} onLoadMore={onLoadMore} />,
    );
    expect(onLoadMore).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Build world/ }));
    expect(onLoadMore).toHaveBeenCalledTimes(1);
    rerender(
      <LogViewer log={page("c2", [])} onLoadMore={onLoadMore} loadingMore />,
    );
    expect(screen.getAllByTestId("step-lines-loading")).toHaveLength(3);

    // The next page still has none of its lines: keep paging.
    rerender(<LogViewer log={page("c3", [])} onLoadMore={onLoadMore} />);
    expect(onLoadMore).toHaveBeenCalledTimes(2);

    const line = {
      id: "w-1",
      t: 10,
      level: "info",
      source: "world",
      text: "seeded db",
    };
    rerender(<LogViewer log={page(null, [line])} onLoadMore={onLoadMore} />);
    expect(screen.getAllByText("seeded db").length).toBeGreaterThan(0);
    expect(onLoadMore).toHaveBeenCalledTimes(2);

    rerender(<LogViewer log={page(null, [])} onLoadMore={onLoadMore} />);
    expect(
      screen.getByText("No lines were logged for this step."),
    ).toBeInTheDocument();
  });

  it("shows honest 4 MiB / 50k lines Download tooltip in compact mode", async () => {
    const log = makeSampleLog();
    render(<LogViewer log={log} compact hideFacts />);
    fireEvent.mouseOver(screen.getByRole("button", { name: "Download" }));
    expect(
      await screen.findByText(
        "Download (up to 4 MiB / 50k lines) · kept 30 days · secrets are hidden",
      ),
    ).toBeInTheDocument();
  });

  describe("sandbox time range", () => {
    const start = formatClock(BASE_START);
    const end = formatClock(BASE_START + 95000);
    const headerFor = (live, endedAt) => {
      const sample = makeSampleLog();
      render(
        <LogViewer
          log={{
            ...sample,
            live,
            outcome: live ? "running" : "failed",
            sandbox: {
              ...sample.sandbox,
              endedAt,
              cleanedAt: null,
              exitCode: live ? null : 1,
            },
          }}
        />,
      );
    };

    it("shows the start to now while live with no end time", () => {
      headerFor(true, null);
      expect(
        screen.getByText(new RegExp(`${start} → now`)),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(new RegExp(`→ ${end}`)),
      ).not.toBeInTheDocument();
    });

    it("shows the start to the end once it is not live", () => {
      headerFor(false, BASE_START + 95000);
      expect(
        screen.getByText(new RegExp(`${start} → ${end}`)),
      ).toBeInTheDocument();
      expect(screen.queryByText(/→ now/)).not.toBeInTheDocument();
    });

    it("keeps the real end while still live after the run ended", () => {
      headerFor(true, BASE_START + 95000);
      expect(
        screen.getByText(new RegExp(`${start} → ${end}`)),
      ).toBeInTheDocument();
      expect(screen.queryByText(/→ now/)).not.toBeInTheDocument();
    });
  });
});

describe("LogExcerpt", () => {
  it("collapses real tracebacks behind Show error and exposes View full log", () => {
    const log = makeSampleLog();
    const onViewAll = vi.fn();
    render(<LogExcerpt log={log} onViewAll={onViewAll} />);

    const box = screen.getByTestId("log-excerpt");
    expect(within(box).getByText("Failed at Run trials")).toBeInTheDocument();
    expect(within(box).queryByTestId("log-excerpt-detail")).toBeNull();
    expect(within(box).queryByText(/KeyError: 'amount'/)).toBeNull();

    fireEvent.click(within(box).getByRole("button", { name: "Show error" }));
    expect(
      within(box).getByTestId("log-excerpt-detail"),
    ).toHaveTextContent(/KeyError: 'amount'/);
    expect(
      within(box).getByRole("button", { name: "Hide error" }),
    ).toBeInTheDocument();

    fireEvent.click(within(box).getByRole("button", { name: "View full log" }));
    expect(onViewAll).toHaveBeenCalledTimes(1);
  });

  it("renders terminal-only ep-failure and failure step logs as a quiet inline row without a box", () => {
    const onViewAll = vi.fn();
    const { rerender } = render(
      <LogExcerpt
        log={{
          kind: "engine",
          steps: [
            {
              id: "raw",
              label: "Raw sandbox log",
              status: "failed",
              lines: [
                {
                  id: "ep-failure",
                  level: "error",
                  text: "the engine hit an error it could not recover from",
                },
              ],
            },
          ],
        }}
        onViewAll={onViewAll}
      />,
    );
    expect(screen.queryByText(/Failed at/)).toBeNull();
    expect(screen.queryByTestId("log-excerpt-detail")).toBeNull();
    expect(screen.queryByRole("button", { name: "Show error" })).toBeNull();
    expect(screen.getByTestId("log-excerpt-terminal")).toHaveTextContent(
      "The engine hit an error it could not recover from",
    );
    fireEvent.click(screen.getByRole("button", { name: "View full log" }));
    expect(onViewAll).toHaveBeenCalledTimes(1);

    rerender(
      <LogExcerpt
        log={{
          kind: "engine",
          steps: [
            {
              id: "failure",
              label: "Failure",
              status: "failed",
              lines: [
                {
                  id: "failure-1",
                  level: "error",
                  text: "sandbox timed out",
                },
              ],
            },
          ],
        }}
      />,
    );
    expect(screen.queryByText("Failed at Failure")).toBeNull();
    expect(screen.getByTestId("log-excerpt-terminal")).toHaveTextContent(
      "Sandbox timed out",
    );
  });

  it("shows trial error heading for trial logs and honors fallbackHeading", () => {
    const trialLog = makeSampleLog({
      kind: "trial",
      steps: [
        {
          id: "run-step",
          label: "Run trials",
          status: "failed",
          lines: [{ id: "t-1", t: 0, level: "error", text: "Tool timeout" }],
        },
      ],
    });
    const { rerender } = render(<LogExcerpt log={trialLog} />);
    expect(screen.getByText("Error in this trial")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show error" }));
    expect(screen.getByText("Tool timeout")).toBeInTheDocument();

    rerender(
      <LogExcerpt
        log={{ steps: [] }}
        fallbackText="Build stopped by user during install."
        fallbackHeading="Build log · Understanding agent (step 2 of 12)"
      />,
    );
    expect(
      screen.getByText("Build log · Understanding agent (step 2 of 12)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Build stopped by user during install."),
    ).toBeInTheDocument();
  });
});

describe("LogsDrawer", () => {
  it("renders null when closed without touching window.matchMedia", () => {
    const origMatchMedia = window.matchMedia;
    Object.defineProperty(window, "matchMedia", {
      configurable: true,
      writable: true,
      value: undefined,
    });
    try {
      const { container } = render(
        <LogsDrawer
          open={false}
          onClose={vi.fn()}
          log={makeSampleLog()}
          title="Build log"
        />,
      );
      expect(container.firstChild).toBeNull();
    } finally {
      Object.defineProperty(window, "matchMedia", {
        configurable: true,
        writable: true,
        value: origMatchMedia,
      });
    }
  });

  it("mounts LogViewer only while open and closes on button click", () => {
    const log = makeSampleLog();
    const onClose = vi.fn();
    const { rerender } = render(
      <LogsDrawer
        open={false}
        onClose={onClose}
        log={log}
        title="Build log"
        subtitle="Environment v2"
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Copy debug details" }),
    ).not.toBeInTheDocument();

    rerender(
      <LogsDrawer
        open
        onClose={onClose}
        log={log}
        title="Build log"
        subtitle="Environment v2"
      />,
    );
    expect(screen.getByText("Build log")).toBeInTheDocument();
    expect(screen.getByText("Environment v2")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy debug details" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("sbx_abc1234567")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Close logs" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows a back arrow and a close X in its header that both call onClose", () => {
    const onClose = vi.fn();
    render(
      <LogsDrawer
        open
        onClose={onClose}
        log={makeSampleLog()}
        title="Code scan"
        backLabel="Back to connect agent"
      />,
    );
    const header = screen.getByTestId("logs-drawer-header");
    const buttons = within(header).getAllByRole("button");
    expect(buttons[0]).toHaveAccessibleName("Back to connect agent");
    expect(buttons[buttons.length - 1]).toHaveAccessibleName("Close logs");

    fireEvent.click(buttons[0]);
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(within(header).getByRole("button", { name: "Close logs" }));
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("labels the back arrow Back when no backLabel is given", () => {
    render(
      <LogsDrawer
        open
        onClose={vi.fn()}
        log={makeSampleLog()}
        title="Build log"
      />,
    );
    expect(
      within(screen.getByTestId("logs-drawer-header")).getByRole("button", {
        name: "Back",
      }),
    ).toBeInTheDocument();
  });

  it("closes on Escape", () => {
    const onClose = vi.fn();
    render(
      <LogsDrawer
        open
        onClose={onClose}
        log={makeSampleLog()}
        title="Build log"
      />,
    );
    fireEvent.keyDown(screen.getByTestId("logs-drawer-header"), {
      key: "Escape",
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onClose.mock.calls[0][1]).toBe("escapeKeyDown");
  });

  it("shows a live '→ now' range even if a stale endedAt timestamp is present", () => {
    const staleEndedAt = BASE_START - 60_000;
    const log = makeSampleLog({
      live: true,
      outcome: "running",
      sandbox: {
        ...makeSampleLog().sandbox,
        startedAt: BASE_START,
        endedAt: staleEndedAt,
      },
    });
    render(<LogViewer log={log} />);
    expect(screen.getByText(/→ now/)).toBeInTheDocument();
  });
});

describe("useLogClock", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("ticks while active and stops when inactive", () => {
    vi.setSystemTime(new Date(BASE_START));
    const { result, rerender } = renderHook(
      ({ active }) => useLogClock(active, 1000),
      { initialProps: { active: true } },
    );
    expect(result.current).toBe(BASE_START);

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(result.current).toBe(BASE_START + 1000);

    rerender({ active: false });
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(result.current).toBe(BASE_START + 1000);
  });
});
