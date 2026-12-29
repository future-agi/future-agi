import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { onlineManager } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { EVIDENCE_REQUEST_TIMEOUT_MS } from "src/api/simulate-environments/evidenceImports";
import { rowSourceLabel } from "../../workspace/scenarios/scenarios.constants";
import {
  ENV,
  ENVS,
  IMPORT,
  IMPORTS,
  PROJECT,
  renderWithQuery,
  review,
  serve,
  sessionPage,
  type Routes,
} from "./evidenceTestKit";

const capability = vi.hoisted(() => ({ allowed: true }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useFeatureAllowed: () => ({ ...capability, isLoading: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useNavigate: () => navigate,
}));

const { default: ErrorFeedPanel } = await import("../ErrorFeedPanel");
const { default: FailingCasesPanel } = await import("../FailingCasesPanel");
const { default: ObservePanel } = await import("../ObservePanel");

const EF_URL = `${ENVS}evidence-sources/error-feed/`;
const EF_SITS_URL = `${ENVS}evidence-sources/error-feed/situations/`;
const FC_URL = `${ENVS}evidence-sources/failing-cases/`;
const IMPORTED_URL = `${ENVS}evidence-sources/imported/`;
const AGENT = "/simulate/agent-definitions/agent-1/";
const SESSIONS = "/tracer/trace-session/list_sessions/";
const TRACES = "/tracer/trace/list_traces_of_session/";

const ISSUES_RESPONSE = {
  linked: true,
  project: { id: PROJECT, name: "Support prod" },
  total: 1,
  limit: 25,
  offset: 0,
  items: [
    {
      id: "iss-uuid-1",
      cluster_id: "ISS-482",
      project_id: PROJECT,
      title: "Agent skipped refund verification",
      description: "Issued refund without checking order status.",
      severity: "high",
      status: "open",
      error_count: 14,
      unique_traces: 12,
      sessions: 8,
      first_seen: "2026-12-01T10:00:00Z",
      last_seen: "2026-12-03T10:00:00Z",
      modality: "text",
      situations_count: 2,
      added_count: 0,
      drafted_count: 0,
      reproduced_count: 0,
    },
  ],
};

const SITUATIONS_RESPONSE = {
  issue_id: "iss-uuid-1",
  cluster_id: "ISS-482",
  title: "Agent skipped refund verification",
  description: "Issued refund without checking order status.",
  severity: "high",
  error_count: 14,
  unique_traces: 12,
  situations: [
    {
      id: "occ-1",
      source_id: "trace-11111111-aaaa",
      unit: "trace",
      trace_id: "trace-11111111-aaaa",
      summary: "Cancelled order refund skipped lookup",
      reason: "prototype",
      started_at: "2026-12-03T09:00:00Z",
      already_added: false,
      already_drafted: false,
    },
    {
      id: "occ-2",
      source_id: "trace-22222222-bbbb",
      unit: "trace",
      trace_id: "trace-22222222-bbbb",
      summary: "Partial refund already imported",
      reason: "prototype",
      started_at: "2026-12-03T08:00:00Z",
      already_added: true,
      already_drafted: false,
    },
  ],
};

const FAILING_RESPONSE = {
  runs: [
    {
      test_execution_id: "exec-1",
      run_test_id: "rt-1",
      run_number: 4,
      status: "COMPLETED",
      agent_version: { id: "v4", version_number: 4 },
      trials: 3,
      total_scenarios: 10,
      outcome_passed: 8,
      outcome_failed: 2,
      pass_rate: 80,
      started_at: "2026-12-03T08:00:00Z",
      completed_at: "2026-12-03T08:10:00Z",
    },
  ],
  selected_run_id: "exec-1",
  cases: [
    {
      scenario: "Refund cancelled order",
      scenario_key: "refund-cancelled",
      runs: 3,
      evaluated: 3,
      passed: 1,
      failed: 2,
      pass_rate: 33.3,
      verdict: "flaky",
      call_ids: ["call-1"],
      failure_context: {
        failed_checks: [
          {
            name: "verify_order_first",
            kind: "sub_goal",
            reason: "Agent issued refund before looking up order",
          },
        ],
        primary_failure_name: "verify_order_first",
        primary_failure_reason: "Agent issued refund before looking up order",
        quote: "Sure, I refunded your order right away.",
        quote_role: "agent",
        quote_turn: 2,
        sample_call_id: "call-1",
      },
      already_added: false,
      already_drafted: false,
    },
  ],
};

const timeoutError = () =>
  Object.assign(new Error("timeout of 30000ms exceeded"), {
    statusCode: undefined,
    transportCode: "ECONNABORTED",
  });

const httpError = (statusCode = 500) =>
  Object.assign(new Error(`Request failed with status code ${statusCode}`), {
    statusCode,
    transportCode: undefined,
  });

function deferred<T = unknown>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.restoreAllMocks();
  navigate.mockReset();
  capability.allowed = true;
});

describe("ErrorFeedPanel", () => {
  it("shows ProductionOffState when workspace turned off Scenarios from production", () => {
    const onSelectSource = vi.fn();
    renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        allowProductionScenarios={false}
        onCreated={vi.fn()}
        onSelectSource={onSelectSource}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(screen.getByTestId("production-scenarios-off")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "From failing cases" }));
    expect(onSelectSource).toHaveBeenCalledWith("failing");
  });

  it("shows upgrade state when ERROR_FEED capability is disallowed", () => {
    capability.allowed = false;
    renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );
    expect(screen.getByTestId("error-feed-unavailable")).toBeInTheDocument();
  });

  it("lists issues, lazily loads situations on expand, and submits error_feed import", async () => {
    const onCreated = vi.fn();
    const { post } = serve(axios, {
      [`GET ${EF_URL}`]: ISSUES_RESPONSE,
      [`GET ${EF_SITS_URL}`]: SITUATIONS_RESPONSE,
      [`POST ${IMPORTS}`]: { id: IMPORT, cases: [] },
      [`POST ${IMPORTS}${IMPORT}/draft/`]: review(),
    });
    renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        onCreated={onCreated}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Agent skipped refund verification"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("error-feed-row-ISS-482"));

    const expanded = await screen.findByTestId("error-feed-situations-ISS-482");
    expect(expanded).toHaveTextContent("Cancelled order refund skipped lookup");
    expect(expanded).toHaveTextContent("Already added");

    fireEvent.click(
      within(expanded).getByRole("checkbox", {
        name: "Pick situation trace-11",
      }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 situation" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Create 1 draft" }),
    );

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post).toHaveBeenCalledWith(
      IMPORTS,
      expect.objectContaining({
        source_kind: "error_feed",
        project_id: PROJECT,
        reproduce: true,
        picks: [
          {
            cluster_id: "ISS-482",
            source_id: "trace-11111111-aaaa",
            unit: "trace",
          },
        ],
      }),
    );
  });

  it("auto-expands and preselects open situations when preselected via ?add=error-feed&issue=", async () => {
    serve(axios, {
      [`GET ${EF_URL}`]: ISSUES_RESPONSE,
      [`GET ${EF_SITS_URL}`]: SITUATIONS_RESPONSE,
    });
    renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        preselected={{ clusterId: "ISS-482" }}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByTestId("error-feed-situations-ISS-482"),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("button", { name: "Continue with 1 situation" }),
    ).toBeEnabled();
  });

  it("clears skeleton on timeout, shows Retry, and recovers when retried", async () => {
    let attempt = 0;
    const { get } = serve(axios, {
      [`GET ${EF_URL}`]: () => {
        attempt += 1;
        return attempt === 1 ? timeoutError() : ISSUES_RESPONSE;
      },
    });

    renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Couldn't load Error Feed issues."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The request timed out. Try again."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(get).toHaveBeenCalledWith(EF_URL, {
      params: expect.objectContaining({ status: "open" }),
      signal: expect.any(AbortSignal),
      timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(
      await screen.findByText("Agent skipped refund verification"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("does not show timeout copy on a non-timeout HTTP error and offers Retry", async () => {
    serve(axios, {
      [`GET ${EF_URL}`]: httpError(500),
    });

    renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Couldn't load Error Feed issues."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText("The request timed out. Try again.")).toBeNull();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("aborts in-flight error-feed request when unmounted", async () => {
    const pending = deferred();
    const get = vi.spyOn(axios, "get").mockReturnValueOnce(pending.promise);

    const { unmount } = renderWithQuery(
      <ErrorFeedPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    const signal = (get.mock.calls[0][1] as { signal: AbortSignal }).signal;
    expect(signal.aborted).toBe(false);

    unmount();
    expect(signal.aborted).toBe(true);
  });
});

describe("FailingCasesPanel", () => {
  it("stays available even when Scenarios from production is off, expands failure detail, and creates variations", async () => {
    const onCreated = vi.fn();
    const { post } = serve(axios, {
      [`GET ${FC_URL}`]: FAILING_RESPONSE,
      [`POST ${IMPORTS}`]: { id: IMPORT, cases: [] },
      [`POST ${IMPORTS}${IMPORT}/draft/`]: review(),
    });
    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        allowProductionScenarios={false}
        onCreated={onCreated}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Refund cancelled order"),
    ).toBeInTheDocument();
    expect(screen.getByText("Flaky · 1/3 passed")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("failing-case-row-refund-cancelled"));

    const detail = await screen.findByTestId(
      "failing-case-detail-refund-cancelled",
    );
    expect(detail).toHaveTextContent(
      "Agent issued refund before looking up order",
    );
    expect(detail).toHaveTextContent("Sure, I refunded your order right away.");

    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Pick failing case Refund cancelled order",
      }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 failing case" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Create 3 drafts" }),
    );

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post).toHaveBeenCalledWith(
      IMPORTS,
      expect.objectContaining({
        source_kind: "failing_case",
        run_id: "exec-1",
        scenario_keys: ["refund-cancelled"],
        variations_per_case: 3,
        reproduce: true,
      }),
    );
  });

  it("renders No completed runs yet when environment has no runs", async () => {
    serve(axios, {
      [`GET ${FC_URL}`]: { runs: [], selected_run_id: "", cases: [] },
    });
    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );
    expect(
      await screen.findByTestId("failing-cases-no-runs"),
    ).toBeInTheDocument();
  });

  it("uses backend selected_run_id when deep-linked run falls outside top runs and keeps picked rows across search", async () => {
    const onCreated = vi.fn();
    const post = vi.fn(() => ({ id: IMPORT, cases: [] }));
    serve(axios, {
      [`GET ${FC_URL}`]: {
        runs: [
          {
            run_number: 5,
            test_execution_id: "exec-5",
            run_test_id: "rt-1",
            outcome_failed: 0,
            outcome_flaky: 0,
            outcome_passed: 3,
            pass_rate: 100,
          },
          {
            run_number: 3,
            test_execution_id: "exec-3",
            run_test_id: "rt-1",
            outcome_failed: 1,
            outcome_flaky: 0,
            outcome_passed: 2,
            pass_rate: 67,
          },
        ],
        selected_run_id: "exec-3",
        cases: [
          {
            scenario_key: "refund-cancelled",
            scenario: "Refund cancelled order",
            verdict: "failed",
            passed: 0,
            failed: 3,
            trials: 3,
            already_added: false,
            already_drafted: false,
          },
        ],
      },
      [`POST ${IMPORTS}`]: post,
      [`POST ${IMPORTS}${IMPORT}/draft/`]: review([]),
    });

    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        preselected={{ runId: "exec-old-outside-top-20" }}
        onCreated={onCreated}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    const checkbox = await screen.findByRole("checkbox", {
      name: "Pick failing case Refund cancelled order",
    });
    fireEvent.click(checkbox);
    // Filter away the picked row — selection must stay intact.
    fireEvent.change(
      screen.getByPlaceholderText("Search by scenario or failed check…"),
      { target: { value: "nonexistent-filter" } },
    );
    expect(
      await screen.findByText("No failing cases match your search."),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 failing case" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Create 3 drafts" }),
    );
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post).toHaveBeenCalledWith(
      expect.objectContaining({
        source_kind: "failing_case",
        run_id: "exec-3",
        scenario_keys: ["refund-cancelled"],
      }),
      undefined,
    );
  });

  it("selects only what the typed search matches when Select all is clicked right away", async () => {
    const [refund] = FAILING_RESPONSE.cases;
    serve(axios, {
      [`GET ${FC_URL}`]: {
        ...FAILING_RESPONSE,
        cases: [
          refund,
          { ...refund, scenario_key: "late", scenario: "Late delivery" },
        ],
      },
    });
    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );
    const user = userEvent.setup();
    await user.type(
      await screen.findByPlaceholderText("Search by scenario or failed check…"),
      "late",
    );
    await user.click(screen.getByRole("button", { name: "Select all" }));
    expect(
      screen.getByRole("button", { name: "Continue with 1 failing case" }),
    ).toBeEnabled();
  });

  it("forwards signal and timeout, clears skeleton on timeout, and recovers on Retry", async () => {
    let attempt = 0;
    const { get } = serve(axios, {
      [`GET ${FC_URL}`]: () => {
        attempt += 1;
        return attempt === 1 ? timeoutError() : FAILING_RESPONSE;
      },
    });

    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Couldn't load failing cases."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The request timed out. Try again."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(get).toHaveBeenCalledWith(FC_URL, {
      params: { run_id: undefined, limit: 20 },
      signal: expect.any(AbortSignal),
      timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(
      await screen.findByText("Refund cancelled order"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("does not show timeout copy on a non-timeout HTTP error and offers Retry", async () => {
    serve(axios, {
      [`GET ${FC_URL}`]: httpError(500),
    });

    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Couldn't load failing cases."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText("The request timed out. Try again.")).toBeNull();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("renders empty state when a completed run has 0 failing cases", async () => {
    serve(axios, {
      [`GET ${FC_URL}`]: {
        runs: FAILING_RESPONSE.runs,
        selected_run_id: "exec-1",
        cases: [],
      },
    });

    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Nothing failed in this run"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  const multiRunPayloads = () => {
    const run4 = FAILING_RESPONSE.runs[0];
    const run3 = {
      ...run4,
      test_execution_id: "exec-3",
      run_number: 3,
      outcome_failed: 1,
    };
    return {
      run4Response: {
        runs: [run4, run3],
        selected_run_id: "exec-1",
        cases: FAILING_RESPONSE.cases,
      },
      run3Response: {
        runs: [run4, run3],
        selected_run_id: "exec-3",
        cases: [
          {
            ...FAILING_RESPONSE.cases[0],
            scenario: "Wrong billing total",
            scenario_key: "wrong-billing",
          },
        ],
      },
    };
  };

  it("hides stale run rows during run switch and clears into Retry on failure", async () => {
    const { run4Response, run3Response } = multiRunPayloads();
    const switchFetch = deferred<{ data: typeof run3Response }>();
    const retryFetch = deferred<{ data: typeof run3Response }>();
    let run3Calls = 0;

    const get = vi.spyOn(axios, "get").mockImplementation((url, config) => {
      if (url !== FC_URL) return Promise.reject(new Error(`Unexpected ${url}`));
      const runId = (config as { params?: { run_id?: string } })?.params
        ?.run_id;
      if (!runId) return Promise.resolve({ data: run4Response });
      run3Calls += 1;
      return run3Calls === 1 ? switchFetch.promise : retryFetch.promise;
    });

    renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      await screen.findByText("Refund cancelled order"),
    ).toBeInTheDocument();

    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByRole("option", { name: /Run #3/ }));

    expect(await screen.findByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByText("Refund cancelled order")).toBeNull();
    expect(screen.getByRole("button", { name: "Select all" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Pick failing cases" }),
    ).toBeDisabled();

    switchFetch.reject(timeoutError());
    expect(
      await screen.findByText("Couldn't load failing cases."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByText("Refund cancelled order")).toBeNull();

    retryFetch.resolve({ data: run3Response });
    expect(await screen.findByText("Wrong billing total")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(get).toHaveBeenCalledTimes(3);
  });

  it("aborts in-flight failing-cases request when unmounted", async () => {
    const pending = deferred();
    const get = vi.spyOn(axios, "get").mockReturnValueOnce(pending.promise);

    const { unmount } = renderWithQuery(
      <FailingCasesPanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    const signal = (get.mock.calls[0][1] as { signal: AbortSignal }).signal;
    expect(signal.aborted).toBe(false);

    unmount();
    expect(signal.aborted).toBe(true);
  });

  it("shows ErrorState instead of stale Run #4 rows when switching runs offline", async () => {
    const { run4Response, run3Response } = multiRunPayloads();
    const get = vi.spyOn(axios, "get").mockImplementation((url, config) => {
      if (url !== FC_URL) return Promise.reject(new Error(`Unexpected ${url}`));
      const runId = (config as { params?: { run_id?: string } })?.params
        ?.run_id;
      return Promise.resolve({
        data: runId === "exec-3" ? run3Response : run4Response,
      });
    });

    try {
      renderWithQuery(
        <FailingCasesPanel
          env={ENV}
          onCreated={vi.fn()}
          onSelectSource={vi.fn()}
          onClose={vi.fn()}
          footer={document.body}
        />,
      );

      expect(
        await screen.findByText("Refund cancelled order"),
      ).toBeInTheDocument();

      onlineManager.setOnline(false);
      fireEvent.mouseDown(screen.getByRole("combobox"));
      fireEvent.click(await screen.findByRole("option", { name: /Run #3/ }));

      expect(
        await screen.findByText("Couldn't load failing cases."),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
      expect(
        screen.queryByText("The request timed out. Try again."),
      ).toBeNull();
      expect(screen.queryByText("Refund cancelled order")).toBeNull();
      expect(get).toHaveBeenCalledTimes(1);

      await act(async () => {
        onlineManager.setOnline(true);
      });
      expect(
        await screen.findByText("Wrong billing total"),
      ).toBeInTheDocument();
      expect(get).toHaveBeenCalledTimes(2);
    } finally {
      onlineManager.setOnline(true);
    }
  });
});

describe("ObservePanel standalone trace auto-switch & imported badges", () => {
  it("switches to Traces when Sessions returns empty on a non-voice project and shows Already added badge", async () => {
    const routes: Routes = {
      [`GET ${AGENT}`]: {
        result: {
          id: "agent-1",
          agent_name: "SDK agent",
          agent_kind: "endpoint",
          agent_type: "chat",
          observability_enabled: false,
          observe_project: { id: PROJECT, name: "SDK traces" },
        },
      },
      [`POST ${SESSIONS}`]: sessionPage([]),
      [`POST ${TRACES}`]: (body) => {
        expect(
          (body as Record<string, unknown> | undefined)?.sort_params,
        ).toBeUndefined();
        return {
          status: true,
          result: {
            table: [
              {
                trace_id: "tr111111-aaaa",
                trace_name: "handle_refund",
                start_time: "2026-12-03T10:00:00Z",
                latency: 420,
                status: "ERROR",
              },
            ],
            metadata: {
              total_rows: 1,
              total_rows_is_lower_bound: false,
              next_cursor: null,
            },
            config: [],
          },
        };
      },
      [`GET ${IMPORTED_URL}`]: {
        statuses: { "tr111111-aaaa": "added" },
      },
    };
    serve(axios, routes);
    renderWithQuery(
      <ObservePanel
        env={ENV}
        onCreated={vi.fn()}
        onSelectSource={vi.fn()}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    expect(await screen.findByText("handle_refund")).toBeInTheDocument();
    expect(await screen.findByText("Already added")).toBeInTheDocument();
    const traceCheckbox = screen.getByRole("checkbox", {
      name: /^Pick trace /,
    }) as HTMLInputElement;
    expect(traceCheckbox).toBeDisabled();
    expect(traceCheckbox.checked).toBe(false);
  });
});

describe("rowSourceLabel provenance chips (X3)", () => {
  it("labels evidence-imported scenarios by origin ahead of suite batch origin", () => {
    expect(
      rowSourceLabel(
        {
          evidenceOrigin: {
            source_kind: "error_feed",
            issue_cluster_id: "ISS-482",
          },
        },
        null,
      ),
    ).toBe("From ISS-482");
    expect(
      rowSourceLabel(
        {
          evidenceOrigin: {
            source_kind: "failing_case",
            run_number: 4,
          },
        },
        null,
      ),
    ).toBe("From Run #4");
    expect(
      rowSourceLabel({ evidenceOrigin: { source_kind: "trace" } }, null),
    ).toBe("Observe");
    expect(
      rowSourceLabel({ evidenceOrigin: { source_kind: "dataset" } }, null),
    ).toBe("Dataset");
    expect(
      rowSourceLabel({ evidenceOrigin: { source_kind: "transcript" } }, null),
    ).toBe("Transcript");
  });
});
