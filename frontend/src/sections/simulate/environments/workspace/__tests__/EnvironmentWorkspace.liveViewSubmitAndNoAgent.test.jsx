import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { LIVE_VIEW_FIXTURES } from "src/api/simulate-environments/__mocks__/liveView";
import {
  SS_KEY_ORG_ID,
  SS_KEY_USER_ID,
  SS_KEY_WORKSPACE_ID,
} from "src/utils/sessionKeys";
import {
  READINESS_LINE_STATUS,
  RUN_SUBMIT_OUTCOME,
} from "../run/liveRunPlan.constants";
import {
  isSubmissionInFlight,
  readUnconfirmedSubmission,
  resetUnconfirmedSubmissionStore,
  writeUnconfirmedSubmission,
} from "../run/unconfirmedSubmissionStore";

let keySeq = 0;
let liveViewAllowed = true;

vi.mock("src/generated/api-contracts/api.zod", async (importOriginal) => ({
  ...(await importOriginal()),
  simulateApiHarnessEnvironmentsEvidenceImportsBodyIdsMax: 50,
  simulateApiHarnessEnvironmentsVersionsCreateAgentVersionBodyPromptMax: 10000,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/api/harness/harness", async (orig) => ({
  ...(await orig()),
  getHarnessJob: vi.fn(),
  harnessIdempotencyKey: vi.fn(() => {
    keySeq += 1;
    return `key-${keySeq}`;
  }),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/api/simulate-environments/prebuilt", () => ({
  usePrebuiltEnvironments: () => ({ data: [], isPending: false }),
}));
vi.mock("src/hooks/useCapabilities", async (orig) => {
  const actual = await orig();
  return {
    ...actual,
    useCapabilities: () => ({
      data: {
        run_limits: { max_executions_per_run: 1000 },
        features: {
          [actual.CAPABILITY.SIMULATE_LIVE_VIEW]: {
            allowed: liveViewAllowed,
          },
        },
      },
    }),
    useFeatureAllowed: (featureId) => ({
      allowed:
        featureId === actual.CAPABILITY.SIMULATE_LIVE_VIEW
          ? liveViewAllowed
          : false,
      reasonCode: null,
      isLoading: false,
      isError: false,
    }),
  };
});
vi.mock("../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));
vi.mock("../WorkspacePanels", () => ({
  default: ({ canRun, onStartRun, runBlockedReason }) => (
    <div
      data-testid="workspace-panels-stub"
      data-can-run={String(Boolean(canRun))}
      data-blocked-reason={runBlockedReason || ""}
    >
      <button
        type="button"
        onClick={() => onStartRun?.(["s2"], 3, { seed: "999" })}
      >
        alternate run selection
      </button>
    </div>
  ),
}));
vi.mock("../../buildEnvironment/console/BuilderConsole", () => ({
  default: () => null,
}));
vi.mock("../../buildEnvironment/building/BuildingStage", () => ({
  default: () => null,
}));
vi.mock("src/pages/dashboard/harness/DesignProgress", () => ({
  default: () => null,
}));
vi.mock("../adaptation/ReviewTheDesign", () => ({ default: () => null }));
vi.mock("../customize/CustomizeTheCopy", () => ({ default: () => null }));
vi.mock("../designReview/DesignReviewStage", () => ({ default: () => null }));
vi.mock("../designReview/ReviewSources", () => ({ default: () => null }));
vi.mock("../designReview/BuildStrip", () => ({ default: () => null }));
vi.mock("../BuildStoppedStrip", () => ({ default: () => null }));
vi.mock("../runs/detail/RunDetail", () => ({
  default: () => <div data-testid="run-detail-page">Run detail view</div>,
}));

const { getHarnessJob } = await import("src/api/harness/harness");
const { enqueueSnackbar } = await import("notistack");
const { default: axios } = await import("src/utils/axios");
const { default: EnvironmentWorkspace } = await import(
  "../EnvironmentWorkspace"
);
const { default: WorkspaceExecutionDetail } = await import(
  "../runs/WorkspaceExecutionDetail"
);
const { resetEnvironmentsStore } = await import(
  "../../store/useEnvironmentsStore"
);

const NOW = "2026-12-04T10:00:00Z";
const CONNECTED_JOB = {
  job: {
    job_id: "job-live",
    metadata: { name: "Customer Support Line" },
    scenario_count: 2,
    agent: { connector: "vapi" },
  },
  versioning: { enabled: true },
  status: { stage: "completed", created_at: NOW },
  credentials: { detected_connectors: ["vapi"] },
  platform: { run_test_id: "rt1", test_execution_id: "ex1" },
  stage_outputs: [],
  scenarios: [
    { scenario_key: "s1", name: "Refund request", instruction: "Ask refund" },
    { scenario_key: "s2", name: "Cancel plan", instruction: "Cancel plan" },
  ],
};

const NO_AGENT_JOB = {
  job: {
    job_id: "job-no-agent",
    metadata: { name: "Unconnected Workspace" },
    scenario_count: 2,
    agent: null,
  },
  versioning: { enabled: true },
  status: { stage: "completed", created_at: NOW },
  credentials: { detected_connectors: [] },
  platform: { run_test_id: "rt1", test_execution_id: "ex1" },
  stage_outputs: [],
  scenarios: [],
};

function LocationProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <div data-testid="location">{`${location.pathname}${location.search}`}</div>
      <button
        type="button"
        onClick={() => navigate("/dashboard/simulate/environments/job-live")}
      >
        switch to env A
      </button>
      <button
        type="button"
        onClick={() => navigate("/dashboard/simulate/environments/job-other")}
      >
        switch to env B
      </button>
      <button
        type="button"
        onClick={() => navigate("/dashboard/simulate/environments")}
      >
        leave workspace
      </button>
    </>
  );
}

const renderWorkspace = (
  entry = "/dashboard/simulate/environments/job-live",
) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <LocationProbe />
        <Routes>
          <Route
            path="/dashboard/simulate/environments"
            element={<div data-testid="environments-list">Environments</div>}
          />
          <Route
            path="/dashboard/simulate/environments/:envId"
            element={<EnvironmentWorkspace />}
          >
            <Route
              path="runs/:testId/:executionId"
              element={<WorkspaceExecutionDetail />}
            />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

describe("EnvironmentWorkspace LV-F12 submit outcomes & no-agent run URL", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    resetEnvironmentsStore();
    window.sessionStorage.clear();
    resetUnconfirmedSubmissionStore();
    window.sessionStorage.setItem(SS_KEY_USER_ID, "user-1");
    window.sessionStorage.setItem(SS_KEY_ORG_ID, "org-1");
    window.sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-1");
    keySeq = 0;
    liveViewAllowed = true;
    enqueueSnackbar.mockReset();
    getHarnessJob.mockReset();
    axios.get.mockReset();
    axios.post.mockReset();
    axios.patch.mockReset();

    axios.get.mockImplementation((url) => {
      if (url.endsWith("/harness-environments/job-live/")) {
        return Promise.resolve({
          data: {
            id: "job-live",
            overview: {
              id: "job-live",
              name: "Customer Support Line",
              status: "completed",
              stage: "completed",
              scenario_count: 2,
              agent: { id: "agent-1", name: "Support Agent" },
              run: { run_test_id: "rt1", test_execution_id: "ex1" },
            },
            settings: {
              agent: {
                connector: "vapi",
                config: { voice_call_timeout_seconds: 600 },
              },
            },
            contract: {
              end_conditions: { max_duration_seconds: 3600, max_turns: null },
            },
          },
        });
      }
      if (url.endsWith("/harness-environments/job-no-agent/")) {
        return Promise.resolve({
          data: {
            id: "job-no-agent",
            overview: {
              id: "job-no-agent",
              name: "Unconnected Workspace",
              scenario_count: 2,
              agent: null,
            },
            settings: { agent: null },
            contract: null,
          },
        });
      }
      if (url.endsWith("/versions/")) {
        return Promise.resolve({
          data: {
            agent: [
              {
                id: "a1",
                label: "v4",
                status: "active",
                is_default: true,
                pickable: true,
              },
            ],
            environment: [
              { id: "e1", label: "v2", status: "active", is_default: true },
            ],
            suite: [
              { id: "s1", label: "v7", status: "active", is_default: true },
            ],
          },
        });
      }
      if (url.endsWith("/members/")) {
        return Promise.resolve({
          data: [{ scenario_key: "s1" }, { scenario_key: "s2" }],
        });
      }
      if (url.endsWith("/run-plan/")) {
        return Promise.resolve({
          data: {
            warnings: [],
            blocked_tools: [],
            runnable: true,
            held_back: 0,
            conversations: 2,
            readiness_lines: [
              {
                check: "cancel",
                status: READINESS_LINE_STATUS.UNTESTED,
                detail: "No run of this agent stopped yet.",
              },
            ],
            blockers: [],
          },
        });
      }
      if (url.endsWith("/capabilities/")) {
        return Promise.resolve({ data: {} });
      }
      return Promise.resolve({ data: { results: [], count: 0 } });
    });
  });

  it("handles 503 run_not_created inline with Try again and retries cleanly (T12)", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    axios.post
      .mockRejectedValueOnce({
        statusCode: 503,
        ...LIVE_VIEW_FIXTURES.runNotCreated503,
      })
      .mockResolvedValueOnce({
        data: {
          run_test_id: "rt1",
          test_execution_id: "ex-recovered",
          versions: { agent: null, environment: null, suite: null },
          warnings: [],
        },
      });

    const user = userEvent.setup();
    renderWorkspace();

    const runSimBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runSimBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(runSimBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    const runScenariosBtn = await screen.findByRole("button", {
      name: "Run 2 scenarios",
    });
    expect(screen.getByTestId("run-plan-limits")).toHaveTextContent(
      "10 min a call · 1 hr run limit",
    );
    await waitFor(() => expect(runScenariosBtn).toBeEnabled(), {
      timeout: 5000,
    });
    await user.click(runScenariosBtn);

    const banner = await screen.findByTestId("run-submit-not-created");
    expect(banner).toHaveTextContent(/No run created/);
    expect(banner).toHaveTextContent(/Nothing was charged\./);
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    const tryAgainBtn = screen.getByRole("button", { name: "Try again" });
    await user.click(tryAgainBtn);

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-live/runs/rt1/ex-recovered",
      ),
    );
    expect(axios.post).toHaveBeenCalledTimes(2);
    expect(axios.post.mock.calls[1][2].headers["Idempotency-Key"]).toBe(
      "key-1",
    );
  });

  it("handles 202 run_submit_unconfirmed with disabled Run and Find submitted run lookup (T13)", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    axios.post.mockResolvedValueOnce({
      data: {
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotency_key: "key-1",
      },
    });

    const baseGet = axios.get.getMockImplementation();
    let lookupCalls = 0;
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/runs/by-idempotency-key/")) {
        lookupCalls += 1;
        if (lookupCalls === 1) {
          return Promise.reject({ statusCode: 404, detail: "Not found" });
        }
        return Promise.resolve({
          data: {
            run_test_id: "rt1",
            test_execution_id: "ex-found",
            status: "running",
          },
        });
      }
      return baseGet(url, config);
    });

    const user = userEvent.setup();
    renderWorkspace();

    const runSimBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runSimBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(runSimBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    const runScenariosBtn = await screen.findByRole("button", {
      name: "Run 2 scenarios",
    });
    await waitFor(() => expect(runScenariosBtn).toBeEnabled(), {
      timeout: 5000,
    });
    await user.click(runScenariosBtn);

    const banner = await screen.findByTestId("run-submit-unconfirmed");
    expect(banner).toHaveTextContent("Couldn't confirm the run started");
    expect(
      screen.getByRole("button", { name: "Run 2 scenarios" }),
    ).toBeDisabled();

    const findBtn = within(banner).getByRole("button", {
      name: "Find submitted run",
    });
    await user.click(findBtn);

    expect(
      await within(banner).findByText(
        "No run found for that submission yet. Check Runs or try again.",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Run 2 scenarios" }),
    ).toBeDisabled();

    // Clicking Open Runs after a 404 lookup preserves the unresolved key, warning banner, and disabled run controls.
    await user.click(within(banner).getByRole("button", { name: "Open Runs" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull(),
    );
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments/job-live?tab=runs",
    );

    const workspaceBanner = await screen.findByTestId("run-submit-unconfirmed");
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
    expect(screen.getByTestId("workspace-panels-stub")).toHaveAttribute(
      "data-can-run",
      "false",
    );

    // Attempting an alternate run entry point with different selection & seed is blocked and posts nothing.
    await user.click(
      screen.getByRole("button", { name: "alternate run selection" }),
    );
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    expect(axios.post).toHaveBeenCalledTimes(1);

    await user.click(
      within(workspaceBanner).getByRole("button", {
        name: "Find submitted run",
      }),
    );
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        "/simulate/api/harness-environments/job-live/runs/by-idempotency-key/",
        { params: { key: "key-1" } },
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-live/runs/rt1/ex-found",
      ),
    );
  });

  it("persists unresolved 202 submission across workspace remount/reload and isolates by user and workspace", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    axios.post.mockResolvedValueOnce({
      data: {
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotency_key: "key-1",
      },
    });

    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/runs/by-idempotency-key/")) {
        return Promise.resolve({
          data: {
            run_test_id: "rt1",
            test_execution_id: "ex-after-reload",
            status: "running",
          },
        });
      }
      return baseGet(url, config);
    });

    const user = userEvent.setup();
    const firstMount = renderWorkspace();

    const runSimBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runSimBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(runSimBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    const runScenariosBtn = await screen.findByRole("button", {
      name: "Run 2 scenarios",
    });
    await waitFor(() => expect(runScenariosBtn).toBeEnabled(), {
      timeout: 5000,
    });
    await user.click(runScenariosBtn);
    await screen.findByTestId("run-submit-unconfirmed");

    // Simulate navigating away or full browser reload (unmount + brand-new QueryClient).
    firstMount.unmount();

    // Another user or workspace does not see user-1/ws-1's unresolved submission.
    window.sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-other");
    const otherWorkspaceMount = renderWorkspace();
    const otherRunBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(otherRunBtn).toBeEnabled(), { timeout: 5000 });
    expect(screen.queryByTestId("run-submit-unconfirmed")).toBeNull();
    otherWorkspaceMount.unmount();

    // Returning to the original user/workspace restores the warning banner, Run guard, and original key.
    window.sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-1");
    const reloadedMount = renderWorkspace();
    const restoredBanner = await screen.findByTestId("run-submit-unconfirmed");
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
    expect(screen.getByTestId("workspace-panels-stub")).toHaveAttribute(
      "data-can-run",
      "false",
    );

    await user.click(
      screen.getByRole("button", { name: "alternate run selection" }),
    );
    expect(axios.post).toHaveBeenCalledTimes(1);

    await user.click(
      within(restoredBanner).getByRole("button", {
        name: "Find submitted run",
      }),
    );
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        "/simulate/api/harness-environments/job-live/runs/by-idempotency-key/",
        { params: { key: "key-1" } },
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-live/runs/rt1/ex-after-reload",
      ),
    );

    // Once resolved, remounting the workspace re-enables Run with no stale banner.
    reloadedMount.unmount();
    renderWorkspace();
    const freshRunBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(freshRunBtn).toBeEnabled(), { timeout: 5000 });
    expect(screen.queryByTestId("run-submit-unconfirmed")).toBeNull();
  });

  it("keeps job duration and per-call timeout separate for backend-shaped chat and voice payloads", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    const baseGet = axios.get.getMockImplementation();

    // Backend chat shape: max_turns + runtime.max_duration_seconds (job ceiling), no call timeout.
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/harness-environments/job-live/")) {
        return Promise.resolve({
          data: {
            id: "job-live",
            overview: {
              id: "job-live",
              name: "Airline Rebooking Assistant",
              status: "completed",
              stage: "completed",
              agent_type: "chat",
              scenario_count: 2,
              agent: { id: "agent-1", name: "Rebooking Agent" },
              run: { run_test_id: "rt1", test_execution_id: "ex1" },
            },
            settings: { agent: { connector: "github", config: {} } },
            contract: {
              end_conditions: { max_duration_seconds: 3600, max_turns: 12 },
            },
          },
        });
      }
      return baseGet(url, config);
    });

    const user = userEvent.setup();
    const chatMount = renderWorkspace();
    const chatRunBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(chatRunBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(chatRunBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    const chatLimits = await screen.findByTestId("run-plan-limits");
    expect(chatLimits).toHaveTextContent("12 turns · 1 hr run limit");
    expect(chatLimits).not.toHaveTextContent(/a call|a conversation/i);
    chatMount.unmount();

    // Backend voice shape without explicit voice_call_timeout_seconds: max_turns is null, job ceiling is 3600s.
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/harness-environments/job-live/")) {
        return Promise.resolve({
          data: {
            id: "job-live",
            overview: {
              id: "job-live",
              name: "Voice Support Line",
              status: "completed",
              stage: "completed",
              agent_type: "voice",
              scenario_count: 2,
              agent: { id: "agent-1", name: "Support Agent" },
              run: { run_test_id: "rt1", test_execution_id: "ex1" },
            },
            settings: { agent: { connector: "vapi", config: {} } },
            contract: {
              end_conditions: { max_duration_seconds: 3600, max_turns: null },
            },
          },
        });
      }
      return baseGet(url, config);
    });

    renderWorkspace();
    const voiceRunBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(voiceRunBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(voiceRunBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    const voiceLimits = await screen.findByTestId("run-plan-limits");
    expect(voiceLimits).toHaveTextContent("1 hr run limit");
    expect(voiceLimits).not.toHaveTextContent(/a call|a conversation/i);
  });

  it("keeps a delayed 202 response scoped to environment A after navigating to environment B", async () => {
    const OTHER_JOB = {
      ...CONNECTED_JOB,
      job: {
        ...CONNECTED_JOB.job,
        job_id: "job-other",
        metadata: { name: "Billing Desk" },
      },
    };
    getHarnessJob.mockImplementation((id) =>
      Promise.resolve(id === "job-other" ? OTHER_JOB : CONNECTED_JOB),
    );
    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/harness-environments/job-other/")) {
        return Promise.resolve({
          data: {
            id: "job-other",
            overview: {
              id: "job-other",
              name: "Billing Desk",
              status: "completed",
              stage: "completed",
              scenario_count: 2,
              agent: { id: "agent-2", name: "Billing Agent" },
              run: { run_test_id: "rt2", test_execution_id: "ex2" },
            },
            settings: {
              agent: {
                connector: "vapi",
                config: { voice_call_timeout_seconds: 600 },
              },
            },
            contract: {
              end_conditions: { max_duration_seconds: 3600, max_turns: null },
            },
          },
        });
      }
      if (url.includes("/harness-environments/job-other/")) {
        return baseGet(url.replace("/job-other/", "/job-live/"), config);
      }
      return baseGet(url, config);
    });

    let resolveEnvASubmit;
    axios.post.mockImplementation((url) => {
      if (url.endsWith("/harness-environments/job-live/run/")) {
        return new Promise((resolve) => {
          resolveEnvASubmit = resolve;
        });
      }
      return Promise.resolve({ data: {} });
    });

    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-live");

    const envARunBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(envARunBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(envARunBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    const dialogRunBtn = await screen.findByRole("button", {
      name: "Run 2 scenarios",
    });
    await user.click(dialogRunBtn);
    await waitFor(() => expect(resolveEnvASubmit).toBeTypeOf("function"));

    await user.click(screen.getByRole("button", { name: "switch to env B" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-other",
      ),
    );
    await waitFor(() => expect(screen.getByText("Billing Desk")).toBeVisible());

    resolveEnvASubmit({
      status: 202,
      data: {
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotency_key: "key-env-a-delayed",
      },
    });

    await waitFor(() =>
      expect(readUnconfirmedSubmission("job-live")).toEqual({
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotencyKey: "key-env-a-delayed",
      }),
    );

    expect(readUnconfirmedSubmission("job-other")).toBeNull();
    expect(screen.queryByTestId("run-submit-unconfirmed")).toBeNull();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Run simulation/ }),
      ).toBeEnabled(),
    );

    await user.click(screen.getByRole("button", { name: "switch to env A" }));
    await waitFor(() =>
      expect(screen.getByTestId("run-submit-unconfirmed")).toBeVisible(),
    );
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
  });

  it("clears only environment A's 202 record when a delayed lookup resolves after navigating to environment B", async () => {
    const OTHER_JOB = {
      ...CONNECTED_JOB,
      job: {
        ...CONNECTED_JOB.job,
        job_id: "job-other",
        metadata: { name: "Billing Desk" },
      },
    };
    getHarnessJob.mockImplementation((id) =>
      Promise.resolve(id === "job-other" ? OTHER_JOB : CONNECTED_JOB),
    );
    const baseGet = axios.get.getMockImplementation();
    let resolveEnvALookup;
    axios.get.mockImplementation((url, config) => {
      if (
        url.endsWith("/harness-environments/job-live/runs/by-idempotency-key/")
      ) {
        return new Promise((resolve) => {
          resolveEnvALookup = resolve;
        });
      }
      if (url.endsWith("/harness-environments/job-other/")) {
        return Promise.resolve({
          data: {
            id: "job-other",
            overview: {
              id: "job-other",
              name: "Billing Desk",
              status: "completed",
              stage: "completed",
              scenario_count: 2,
              agent: { id: "agent-2", name: "Billing Agent" },
              run: { run_test_id: "rt2", test_execution_id: "ex2" },
            },
            settings: {
              agent: {
                connector: "vapi",
                config: { voice_call_timeout_seconds: 600 },
              },
            },
            contract: {
              end_conditions: { max_duration_seconds: 3600, max_turns: null },
            },
          },
        });
      }
      if (url.includes("/harness-environments/job-other/")) {
        return baseGet(url.replace("/job-other/", "/job-live/"), config);
      }
      return baseGet(url, config);
    });

    writeUnconfirmedSubmission("job-live", {
      code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
      idempotencyKey: "key-env-a-lookup",
    });
    writeUnconfirmedSubmission("job-other", {
      code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
      idempotencyKey: "key-env-b-lookup",
    });

    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-live");

    const envABanner = await screen.findByTestId("run-submit-unconfirmed");
    await user.click(
      within(envABanner).getByRole("button", { name: "Find submitted run" }),
    );
    await waitFor(() => expect(resolveEnvALookup).toBeTypeOf("function"));

    await user.click(screen.getByRole("button", { name: "switch to env B" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-other",
      ),
    );
    await waitFor(() => expect(screen.getByText("Billing Desk")).toBeVisible());

    resolveEnvALookup({
      data: {
        run_test_id: "rt-found-a",
        test_execution_id: "ex-found-a",
        status: "running",
      },
    });

    await waitFor(() =>
      expect(readUnconfirmedSubmission("job-live")).toBeNull(),
    );

    expect(readUnconfirmedSubmission("job-other")).toEqual({
      code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
      idempotencyKey: "key-env-b-lookup",
    });
    expect(screen.getByTestId("run-submit-unconfirmed")).toBeVisible();
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments/job-other",
    );

    await user.click(screen.getByRole("button", { name: "switch to env A" }));
    await waitFor(() =>
      expect(screen.queryByTestId("run-submit-unconfirmed")).toBeNull(),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Run simulation/ }),
      ).toBeEnabled(),
    );
  });

  it("updates a remounted workspace instance when a delayed 202 resolves after unmount and blocks duplicate POSTs", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    let resolveDelayedSubmit;
    axios.post.mockImplementation((url) => {
      if (url.endsWith("/harness-environments/job-live/run/")) {
        return new Promise((resolve) => {
          resolveDelayedSubmit = resolve;
        });
      }
      return Promise.resolve({ data: {} });
    });

    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-live");

    const runBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(runBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    await user.click(
      await screen.findByRole("button", { name: "Run 2 scenarios" }),
    );
    await waitFor(() => expect(resolveDelayedSubmit).toBeTypeOf("function"));
    expect(axios.post).toHaveBeenCalledTimes(1);

    // Leave the workspace completely so Instance 1 unmounts while the POST is still pending.
    await user.click(screen.getByRole("button", { name: "leave workspace" }));
    await waitFor(() =>
      expect(screen.getByTestId("environments-list")).toBeVisible(),
    );

    // Reopen the same environment (mounts fresh Instance 2) BEFORE the delayed 202 arrives.
    await user.click(screen.getByRole("button", { name: "switch to env A" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Run simulation/ }),
      ).toBeDisabled(),
    );
    expect(isSubmissionInFlight("job-live")).toBe(true);
    await user.click(
      screen.getByRole("button", { name: "alternate run selection" }),
    );
    expect(axios.post).toHaveBeenCalledTimes(1);

    // Resolve Instance 1's delayed POST with 202 run_submit_unconfirmed.
    resolveDelayedSubmit({
      status: 202,
      data: {
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotency_key: "key-remount-delayed-202",
      },
    });

    // Instance 2 reacts immediately: shows the amber warning banner and blocks any second POST.
    const banner = await screen.findByTestId("run-submit-unconfirmed");
    expect(banner).toHaveTextContent("Couldn't confirm the run started");
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
    expect(isSubmissionInFlight("job-live")).toBe(false);

    await user.click(
      screen.getByRole("button", { name: "alternate run selection" }),
    );
    expect(axios.post).toHaveBeenCalledTimes(1);

    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (
        url.endsWith("/harness-environments/job-live/runs/by-idempotency-key/")
      ) {
        expect(config?.params).toEqual({ key: "key-remount-delayed-202" });
        return Promise.resolve({
          data: {
            run_test_id: "rt-remount-found",
            test_execution_id: "ex-remount-found",
            status: "running",
          },
        });
      }
      return baseGet(url, config);
    });

    await user.click(
      within(banner).getByRole("button", { name: "Find submitted run" }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-live/runs/rt-remount-found/ex-remount-found",
      ),
    );
    expect(readUnconfirmedSubmission("job-live")).toBeNull();
  });

  it("does not navigate from an unmounted workspace instance when a delayed 200 run start resolves", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    let resolveDelayedConfirm;
    axios.post.mockImplementation((url) => {
      if (url.endsWith("/harness-environments/job-live/run/")) {
        return new Promise((resolve) => {
          resolveDelayedConfirm = resolve;
        });
      }
      return Promise.resolve({ data: {} });
    });

    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-live");

    const runBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(runBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));

    await user.click(
      await screen.findByRole("button", { name: "Run 2 scenarios" }),
    );
    await waitFor(() => expect(resolveDelayedConfirm).toBeTypeOf("function"));

    // Unmount workspace by navigating away before the 200 response arrives.
    await user.click(screen.getByRole("button", { name: "leave workspace" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments",
      ),
    );

    resolveDelayedConfirm({
      status: 200,
      data: {
        run_test_id: "rt-late-200",
        test_execution_id: "ex-late-200",
      },
    });

    await waitFor(() => expect(isSubmissionInFlight("job-live")).toBe(false));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments",
    );
    expect(screen.getByTestId("environments-list")).toBeVisible();
  });

  it("does not clear a newer 202 submission B when a stale delayed lookup for key A resolves", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    writeUnconfirmedSubmission("job-live", {
      code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
      idempotencyKey: "key-a-stale",
    });

    const baseGet = axios.get.getMockImplementation();
    let resolveStaleLookupA;
    let lookupACount = 0;
    axios.get.mockImplementation((url, config) => {
      if (
        url.endsWith("/harness-environments/job-live/runs/by-idempotency-key/")
      ) {
        lookupACount += 1;
        if (lookupACount === 1) {
          return new Promise((resolve) => {
            resolveStaleLookupA = resolve;
          });
        }
        return Promise.resolve({
          data: {
            run_test_id: "rt-a-resolved",
            test_execution_id: "ex-a-resolved",
            status: "running",
          },
        });
      }
      return baseGet(url, config);
    });

    axios.post.mockImplementation((url) => {
      if (url.endsWith("/harness-environments/job-live/run/")) {
        return Promise.resolve({
          status: 202,
          data: {
            code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
            idempotency_key: "key-b-newer",
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-live");

    // Start lookup A in Instance 1 (stays pending).
    const firstBanner = await screen.findByTestId("run-submit-unconfirmed");
    await user.click(
      within(firstBanner).getByRole("button", { name: "Find submitted run" }),
    );
    await waitFor(() => expect(resolveStaleLookupA).toBeTypeOf("function"));

    // Unmount Instance 1 and remount Instance 2 on the same environment.
    await user.click(screen.getByRole("button", { name: "leave workspace" }));
    await waitFor(() =>
      expect(screen.getByTestId("environments-list")).toBeVisible(),
    );
    await user.click(screen.getByRole("button", { name: "switch to env A" }));

    // Resolve key A in Instance 2, return to workspace, and submit newer run B (202).
    const secondBanner = await screen.findByTestId("run-submit-unconfirmed");
    await user.click(
      within(secondBanner).getByRole("button", { name: "Find submitted run" }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-live/runs/rt-a-resolved/ex-a-resolved",
      ),
    );
    await user.click(screen.getByRole("button", { name: "switch to env A" }));

    const runBtn = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runBtn).toBeEnabled(), { timeout: 5000 });
    await user.click(runBtn);
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));
    await user.click(
      await screen.findByRole("button", { name: "Run 2 scenarios" }),
    );

    await screen.findByTestId("run-submit-unconfirmed");
    expect(readUnconfirmedSubmission("job-live")).toEqual({
      code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
      idempotencyKey: "key-b-newer",
    });
    expect(axios.post).toHaveBeenCalledTimes(1);

    // Now resolve the stale delayed lookup for key A.
    resolveStaleLookupA({
      data: {
        run_test_id: "rt-a-stale",
        test_execution_id: "ex-a-stale",
        status: "running",
      },
    });
    await new Promise((resolve) => setTimeout(resolve, 50));

    // Submission B's 202 record, banner, route, and duplicate-submit guard remain intact.
    expect(readUnconfirmedSubmission("job-live")).toEqual({
      code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
      idempotencyKey: "key-b-newer",
    });
    expect(screen.getByTestId("run-submit-unconfirmed")).toBeVisible();
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments/job-live",
    );

    await user.click(
      screen.getByRole("button", { name: "alternate run selection" }),
    );
    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it("renders no-agent state with Overview link when opening a run URL without a connected agent (F25)", async () => {
    getHarnessJob.mockResolvedValue(NO_AGENT_JOB);
    renderWorkspace(
      "/dashboard/simulate/environments/job-no-agent/runs/rt1/ex1",
    );

    const noAgent = await screen.findByTestId("run-no-agent-state");
    expect(noAgent).toHaveTextContent(
      "Not ready to run · Connect an agent on Overview",
    );
    expect(screen.queryByTestId("run-detail-page")).toBeNull();

    const overviewLink = within(noAgent).getByRole("link", {
      name: "Open Overview",
    });
    expect(overviewLink).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/job-no-agent?tab=overview",
    );
  });

  it("renders RunDetail normally on a run URL when an agent is connected or flag is off", async () => {
    getHarnessJob.mockResolvedValue(CONNECTED_JOB);
    renderWorkspace("/dashboard/simulate/environments/job-live/runs/rt1/ex1");
    expect(await screen.findByTestId("run-detail-page")).toBeVisible();
    expect(screen.queryByTestId("run-no-agent-state")).toBeNull();
  });

  it("preserves flag-off run URL behavior when simulate.liveView is disabled", async () => {
    liveViewAllowed = false;
    getHarnessJob.mockResolvedValue(NO_AGENT_JOB);
    renderWorkspace(
      "/dashboard/simulate/environments/job-no-agent/runs/rt1/ex1",
    );
    expect(await screen.findByTestId("run-detail-page")).toBeVisible();
    expect(screen.queryByTestId("run-no-agent-state")).toBeNull();
  });
});
