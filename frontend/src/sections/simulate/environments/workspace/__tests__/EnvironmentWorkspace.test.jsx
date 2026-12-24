import { describe, it, expect, beforeEach, vi } from "vitest";
import { flushSync } from "react-dom";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  queryScenarioFixture,
  SAMPLE_ROWS,
} from "src/api/simulate-environments/_fixtures/scenariosFixtures";
import userEvent from "@testing-library/user-event";
import { clearScenarioSelection } from "../../buildEnvironment/console/scenarioSelectionBus";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { BUILD_STOPPED_COPY } from "../workspace.constants";

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, enqueueSnackbar: vi.fn() };
});

// getHarnessJob resolves the harness-backed environment; listHarnessJobs is
// exported for parity with the other consumers of this module.
vi.mock("src/api/harness/harness", () => ({
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
  harnessIdempotencyKey: vi.fn(() => "idem-key-1"),
  sendHarnessConversationMessage: vi.fn(),
}));

// Keep the real `endpoints` so the executions URL assertion is genuine; only
// the axios instance is stubbed.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});

const { enqueueSnackbar } = await import("notistack");
const { getHarnessJob, sendHarnessConversationMessage } = await import(
  "src/api/harness/harness"
);
const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { default: EnvironmentWorkspace } = await import(
  "../EnvironmentWorkspace"
);
const { default: WorkspaceExecutionDetail } = await import(
  "../runs/WorkspaceExecutionDetail"
);
const { default: WorkspaceRunCompare } = await import(
  "../runs/compare/WorkspaceRunCompare"
);
const { compareRunsResponse, RUN } = await import(
  "src/api/simulate-environments/_fixtures/compareRuns"
);
const { useEnvironmentsStore, resetEnvironmentsStore } = await import(
  "../../store/useEnvironmentsStore"
);
const { emptyEnvState } = await import("../../store/envState");
const { seedFromTemplate } = await import("../helpers/seedEnvState");
const { CONSOLE_COPY, PIPELINE_CHECKS_COPY } = await import(
  "../../buildEnvironment/build.constants"
);
const { REVIEW_COPY } = await import("../designReview/designReview.constants");
const environmentModule = await import(
  "src/api/simulate-environments/environment"
);
const { SAVE_GRACE_MS } = environmentModule;

const NOW = "2026-09-15T09:00:00Z";

const TEMPLATE = {
  id: "env-1",
  name: "Refund Copilot",
  surface: "voice",
  tagline: "Inbound phone support for an online storefront",
  tools: [{ name: "issue_refund", desc: "Issues a refund." }],
  rules: ["Never refund twice"],
  seed: { tables: [{ name: "orders", rows: 500 }] },
  evalPreset: ["task_success", "tone"],
};

const JOB_SCENARIO = {
  scenario_key: "refund-happy-path",
  name: "refund_happy_path",
  instruction: "Ask for a refund on a delivered order.",
};

// A completed harness job with the platform ids at the TOP LEVEL (sibling of
// job/status), the run-test bridge the workspace runs against.
const COMPLETED_JOB = {
  job: {
    job_id: "job-done",
    metadata: { name: "Done Environment" },
    scenario_count: 3,
    agent: { connector: "livekit" },
  },
  status: { stage: "completed", created_at: NOW },
  credentials: { detected_connectors: ["livekit"] },
  platform: { run_test_id: "rt1", test_execution_id: "ex1" },
  stage_outputs: [],
  // Run needs scenarios, and a real env takes them only from the run's own
  // data (no fixture pool), so the completed job carries one.
  scenarios: [JOB_SCENARIO],
};

// A still-building job: no platform bridge yet, a non-terminal stage. The
// workspace hosts the build experience (pipeline + hero) for it in place.
const BUILDING_JOB = {
  job: {
    job_id: "job-build",
    metadata: { name: "Building Environment" },
    scenario_count: 3,
    agent: { connector: "livekit" },
  },
  // A stage that is genuinely still assembling the world.
  status: { stage: "generating_environment", created_at: NOW },
  credentials: { detected_connectors: ["livekit"] },
  stage_outputs: [],
};

// The completed job's environment detail before the build authored a contract:
// it loads, but every section is still empty, so the job poll fills the page.
const DETAIL_NOT_AUTHORED = {
  id: "job-done",
  overview: { id: "job-done", name: "Done Environment" },
  contract: null,
};

const EXECUTIONS = {
  results: [
    {
      id: "ex1",
      status: "Completed",
      start_time: "2026-01-14T09:12:00.000Z",
      agent_version: "v1",
      total_chats: 12,
      success_rate: 100,
    },
  ],
  count: 1,
};

// The run DETAIL now reads the v3 run-results contract (`runResultsV3.calls`
// returns `{ execution: {...} }`), not the executions list `EXECUTIONS` feeds
// the Runs-tab summary from. The `execution` carries its own server-stamped
// ordinal + agent version — the identity the full-page RunDetail header shows.
const RUN_DETAIL_V3 = {
  execution: {
    id: "ex1",
    ordinal: 1,
    agent_version: "v1",
    agent_type: "VOICE",
    status: "completed",
    started_at: "2026-01-14T09:12:00.000Z",
    completed_at: "2026-01-14T09:22:00.000Z",
    summary: {
      total: 12,
      measured: 12,
      pass_rate: 100,
      outcomes: { passed: 12, failed: 0, error: 0, inconclusive: 0 },
      duration: { average: 50 },
    },
  },
};

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <div data-testid="location">{`${pathname}${search}`}</div>;
}

// The workspace reads theme.palette.status / .data, so render with the app theme.
const appTheme = createTheme({ palette: palette("light") });

function renderWorkspace(entry, cachedJob) {
  const client = new QueryClient({
    // harnessJobQuery sets its own `retry` fn (no-retry on 404), which overrides
    // the client default; retryDelay:0 keeps the non-404 retry path instant here.
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  if (cachedJob) {
    client.setQueryData(["harness-job", "job-build"], cachedJob);
  }
  const rendered = render(
    <ThemeProvider theme={appTheme}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[entry]}>
          <LocationProbe />
          <Routes>
            <Route
              path="/dashboard/simulate/environments/:envId"
              element={<EnvironmentWorkspace />}
            >
              <Route
                path="runs/:testId/:executionId"
                element={<WorkspaceExecutionDetail />}
              />
              <Route path="compare" element={<WorkspaceRunCompare />} />
            </Route>
            <Route
              path="/dashboard/simulate/environments"
              element={<div>environments-list</div>}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { ...rendered, client };
}

// Mirror socket invalidation without waiting for fallback polling.
async function pushJobUpdate(client, update) {
  getHarnessJob.mockResolvedValue(update);
  await act(async () => {
    await client.invalidateQueries({
      queryKey: ["harness-job", update.job.job_id],
    });
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
  });
}

const seedClientEnv = (env, envState) =>
  useEnvironmentsStore.setState({
    workspaceEnvs: { [env.id]: env },
    byEnv: { [env.id]: envState },
  });

describe("EnvironmentWorkspace route shell", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    // jsdom has no layout, so the console's scroll-to-bottom is a no-op here.
    Element.prototype.scrollIntoView = vi.fn();
    resetEnvironmentsStore();
    // The scenario selection is module-level; clear it so a leaked selection
    // can't bleed into an unrelated test's chat send.
    clearScenarioSelection();
    getHarnessJob.mockReset();
    axios.get.mockReset();
    // The Runs-tab summary reads the executions list; the run DETAIL reads the
    // v3 run-results contract. Route each to its own shape so the full-page
    // RunDetail can resolve its identity header. The environment detail
    // (GET /harness-environments/{id}/) answers for the two known jobs with no
    // contract authored, so these tests exercise the job-poll path; any other
    // id 404s, since answering it would make every unknown id resolve to a
    // garbage environment.
    axios.get.mockImplementation((url) => {
      const known = url.match(
        /\/harness-environments\/(job-done|job-build)\/$/,
      );
      if (known) {
        return Promise.resolve({
          data: {
            ...DETAIL_NOT_AUTHORED,
            id: known[1],
            overview: { id: known[1] },
          },
        });
      }
      if (/\/harness-environments\/[^/]+\/$/.test(url)) {
        return Promise.reject(
          Object.assign(new Error("Not found"), { statusCode: 404 }),
        );
      }
      return Promise.resolve({
        data:
          url === endpoints.runResultsV3.calls("ex1")
            ? RUN_DETAIL_V3
            : EXECUTIONS,
      });
    });
  });

  it("resumes the existing Runs table on a direct link without opening approval", async () => {
    getHarnessJob.mockResolvedValue({
      ...COMPLETED_JOB,
      job: {
        ...COMPLETED_JOB.job,
        metadata: {
          name: "Internal knowledge · Shadow",
          adaptation: { mode: "run" },
          adaptation_result: { composition_id: "ready-env" },
        },
      },
      status: { state: "completed", stage: "completed" },
    });
    renderWorkspace("/dashboard/simulate/environments/job-done");
    expect(await screen.findByRole("tab", { name: /Runs/ })).toBeVisible();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/environments/job-done?tab=runs",
      ),
    );
    expect(
      screen.queryByRole("button", { name: "Approve and build" }),
    ).toBeNull();
    expect(screen.getAllByText("Starting")).toHaveLength(2);
    expect(screen.getByRole("tab", { name: /Runs/ })).toBeVisible();
    expect(screen.getByRole("tab", { name: /Overview/ })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
    expect(
      axios.get.mock.calls.some(([url]) =>
        String(url).includes("/test-executions/"),
      ),
    ).toBe(false);
  });

  it("inspects the same automatic job and returns to Runs without creating or approving a job", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: { ...BUILDING_JOB.job, metadata: { adaptation: { mode: "run" } } },
    });
    const previousGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, ...args) =>
      String(url).includes("/harness-adaptations/job-build/design/")
        ? Promise.resolve({
            data: {
              state: "checking",
              world: {
                title: "Internal knowledge",
                records: {},
                tools: [],
                rules: [],
                people: [],
              },
              agent: { name: "Shadow", version: "v2" },
              scenarios: [],
              fit: {
                rows: [],
                unmeasured: [],
                agent_tools: [],
                platform_actions: [],
              },
              conflicts: { conflicts: [], checked: true },
            },
          })
        : previousGet(url, ...args),
    );
    renderWorkspace("/dashboard/simulate/environments/job-build?tab=runs");
    fireEvent.click((await screen.findAllByText("Adapting")).at(-1));
    expect(
      await screen.findByText("Internal knowledge · Shadow"),
    ).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/environments/job-build?view=adaptation",
    );
    expect(
      screen.queryByRole("button", { name: "Approve and build" }),
    ).toBeNull();
    fireEvent.click(screen.getAllByRole("button", { name: "Back to run" })[0]);
    expect(await screen.findByRole("tab", { name: /Runs/ })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/environments/job-build?tab=runs",
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("keeps an automatic job visible when status refresh fails and retries only the read", async () => {
    const automatic = {
      ...BUILDING_JOB,
      job: { ...BUILDING_JOB.job, metadata: { adaptation: { mode: "run" } } },
    };
    getHarnessJob.mockResolvedValue(automatic);
    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build?tab=runs",
    );
    await screen.findByRole("link", { name: "View adaptation" });
    getHarnessJob.mockRejectedValue(new Error("temporarily unavailable"));
    await act(async () => {
      await client.refetchQueries({ queryKey: ["harness-job", "job-build"] });
    });
    expect(
      await screen.findByText(/Couldn't refresh this run's status/),
    ).toBeVisible();
    expect(screen.getByRole("link", { name: "View adaptation" })).toBeVisible();
    getHarnessJob.mockResolvedValue(automatic);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(
        screen.queryByText(/Couldn't refresh this run's status/),
      ).toBeNull(),
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("opens the composition Runs tab when the automatic run arrives", async () => {
    getHarnessJob.mockImplementation((id) =>
      Promise.resolve(
        id === "job-build"
          ? {
              ...BUILDING_JOB,
              job: {
                ...BUILDING_JOB.job,
                metadata: {
                  adaptation: { mode: "run" },
                  adaptation_result: {
                    composition_id: "job-done",
                    run: { run_test_id: "rt1", test_execution_id: "ex1" },
                  },
                },
              },
              status: { state: "completed", stage: "completed" },
            }
          : COMPLETED_JOB,
      ),
    );
    renderWorkspace("/dashboard/simulate/environments/job-build");
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-done?tab=runs",
      ),
    );
  });

  it("renders a seeded client env: name, Live pill and its tabs, without Runs before a run", async () => {
    seedClientEnv(TEMPLATE, {
      ...emptyEnvState(),
      agent: { name: "Support agent" },
      scenarios: [{ id: "s1" }],
    });

    renderWorkspace("/dashboard/simulate/environments/env-1");

    // The name also appears in the Overview capability graph (an SVG <text>),
    // so scope the header match to its <p>.
    expect(
      await screen.findByText("Refund Copilot", { selector: "p" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
    ["Overview", "World", "Scenarios", "Evaluations"].forEach((label) =>
      expect(
        screen.getByRole("tab", { name: new RegExp(label) }),
      ).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: "Settings" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /Runs/ })).toBeNull();
  });

  it("pins a message another page left for the builder", async () => {
    seedClientEnv(TEMPLATE, {
      ...emptyEnvState(),
      agent: { name: "Support agent" },
      scenarios: [{ id: "s1" }],
    });

    renderWorkspace({
      pathname: "/dashboard/simulate/environments/env-1",
      search: "?tab=scenarios",
      state: { builderMessage: "Add more cases like refund-over-200" },
    });

    expect(
      await screen.findByText("Add more cases like refund-over-200"),
    ).toBeInTheDocument();
    // Dropping the state keeps the tab the user was sent to.
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments/env-1?tab=scenarios",
    );
  });

  it("lands ?tab=runs on the Overview while the env has no runs", async () => {
    seedClientEnv(TEMPLATE, {
      ...emptyEnvState(),
      agent: { name: "Support agent" },
      scenarios: [{ id: "s1" }],
    });

    renderWorkspace("/dashboard/simulate/environments/env-1?tab=runs");

    expect(
      await screen.findByRole("tab", { name: /Overview/ }),
    ).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("tab", { name: /Runs/ })).toBeNull();
    expect(screen.queryByText("Pre-flight")).toBeNull();
  });

  it("shows the app loader, not a blank page, while the environment is being resolved", async () => {
    getHarnessJob.mockReturnValue(new Promise(() => {}));
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      /\/harness-environments\/job-pending\/$/.test(url)
        ? new Promise(() => {})
        : base(url),
    );

    renderWorkspace("/dashboard/simulate/environments/job-pending");

    expect(
      await screen.findByRole("status", { name: "Loading" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Environment not found")).toBeNull();
  });

  it.each(["not-found", "server-error"])(
    "shows %s instead of an endless automatic-run spinner when resolution fails",
    async (failure) => {
      const resolveSpy = vi
        .spyOn(environmentModule, "useEnvironment")
        .mockReturnValue({
          env: null,
          source: null,
          notFound: failure === "not-found",
          error: failure === "server-error" ? new Error("Unavailable") : null,
          refetch: vi.fn(),
        });
      const cachedJob = {
        ...BUILDING_JOB,
        job: { ...BUILDING_JOB.job, metadata: { adaptation: { mode: "run" } } },
      };
      const { client } = renderWorkspace(
        "/dashboard/simulate/environments/job-build",
        cachedJob,
      );
      try {
        await waitFor(() => expect(client.isFetching()).toBe(0));
        expect(
          screen.getByText(
            failure === "not-found"
              ? "Environment not found"
              : /Couldn.t load this environment/,
          ),
        ).toBeVisible();
        expect(screen.queryByRole("status", { name: "Loading" })).toBeNull();
        if (failure === "server-error") {
          expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
        }
      } finally {
        cleanup();
        resolveSpy.mockRestore();
      }
    },
  );

  it("shows the not-found state for an unknown id", async () => {
    // The axios interceptor rejects with statusCode (not response.status).
    const err = Object.assign(new Error("job not found"), { statusCode: 404 });
    getHarnessJob.mockRejectedValue(err);

    renderWorkspace("/dashboard/simulate/environments/nope");

    expect(
      await screen.findByText("Environment not found"),
    ).toBeInTheDocument();
  });

  it("shows a recoverable error state (not a blank page) when the fetch fails non-404", async () => {
    const err = Object.assign(new Error("Server error"), { statusCode: 500 });
    getHarnessJob.mockRejectedValue(err);

    renderWorkspace("/dashboard/simulate/environments/boom");

    // The error state renders with a Retry — never the silent blank placeholder,
    // and not the 404 "not found" copy.
    expect(
      await screen.findByText(/Couldn.t load this environment/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText("Environment not found")).toBeNull();
  });

  it("moves repeats into the run plan for harness environments (no header Repeats menu)", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      /\/harness-environments\/job-done\/$/.test(url)
        ? Promise.resolve({
            data: {
              ...DETAIL_NOT_AUTHORED,
              overview: {
                ...DETAIL_NOT_AUTHORED.overview,
                status: "completed",
                agent_type: "chat",
                scenario_count: 8,
                run: { run_test_id: "rt1", test_execution_id: "ex1" },
              },
              composition: {
                alignment: {
                  unscorable: [
                    { scenario_key: "reply", reason: "no tool" },
                    { scenario_key: "draft", reason: "no tool" },
                  ],
                },
              },
            },
          })
        : base(url),
    );

    renderWorkspace("/dashboard/simulate/environments/job-done");

    await screen.findByRole("button", { name: /^Run/ }, { timeout: 8000 });
    expect(screen.queryByText(/^Repeats:/)).toBeNull();
  });

  it("offers a retry instead of half-filled tabs when the environment detail fails", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    let detailCalls = 0;
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) => {
      if (/\/harness-environments\/job-done\/$/.test(url)) {
        detailCalls += 1;
        // Fails until the user retries; the query's own retries count too.
        return detailCalls <= 4
          ? Promise.reject(
              Object.assign(new Error("Server error"), { statusCode: 500 }),
            )
          : Promise.resolve({ data: DETAIL_NOT_AUTHORED });
      }
      return base(url);
    });
    const user = userEvent.setup();

    renderWorkspace("/dashboard/simulate/environments/job-done");

    expect(
      await screen.findByText(
        /Couldn.t load this environment.s details/,
        {},
        { timeout: 8000 },
      ),
    ).toBeInTheDocument();
    // None of the tabs render on the job poll alone: no guessed channel, no
    // "No agent attached", no sample cards.
    expect(screen.queryByRole("tab", { name: /Overview/ })).toBeNull();
    expect(screen.queryByText("No agent attached")).toBeNull();
    // Nor can a run start without them.
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByRole("tab", { name: /Overview/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Couldn.t load this environment.s details/),
    ).toBeNull();
  }, 15000);

  it("holds the tabs back, and Run with them, while the environment detail is on its way", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      /\/harness-environments\/job-done\/$/.test(url)
        ? new Promise(() => {})
        : base(url),
    );

    // A revisit: this environment's agent and scenarios are already in the
    // client store, so Run would be ready on its own; only the missing detail
    // holds it back.
    useEnvironmentsStore.setState({
      byEnv: {
        "job-done": {
          ...emptyEnvState(),
          agent: { typeId: "livekit", via: "endpoint", values: {} },
          scenarios: [{ id: "scenario-a", name: "scenario-a" }],
        },
      },
    });

    renderWorkspace("/dashboard/simulate/environments/job-done");

    const runButton = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    expect(runButton).toBeDisabled();
    expect(screen.queryByRole("tab", { name: /Overview/ })).toBeNull();
    expect(screen.queryByText(/^\d+ scenarios?$/)).toBeNull();
    // The tab area shows the loader rather than an empty pane.
    expect(screen.getAllByRole("status").length).toBeGreaterThan(0);
  });

  it("counts scenarios from the environment detail, not the seeded job list", async () => {
    // The job poll seeds no scenarios; the detail says the suite has 3.
    getHarnessJob.mockResolvedValue({ ...COMPLETED_JOB, scenarios: [] });
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      /\/harness-environments\/job-done\/$/.test(url)
        ? Promise.resolve({
            data: {
              ...DETAIL_NOT_AUTHORED,
              overview: { id: "job-done", scenario_count: 3 },
            },
          })
        : base(url),
    );

    renderWorkspace("/dashboard/simulate/environments/job-done");

    const runButton = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runButton).toBeEnabled());
    expect(
      await screen.findByRole("tab", { name: /Scenarios\s*3/ }),
    ).toBeInTheDocument();
  });

  it("resolves a harness job: Run enabled, runs listed, row opens the detail", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const user = userEvent.setup();

    renderWorkspace("/dashboard/simulate/environments/job-done?tab=runs");

    // Header Run simulation is enabled for a built harness job.
    const runButton = await screen.findByRole("button", {
      name: /Run simulation/,
    });
    await waitFor(() => expect(runButton).toBeEnabled());

    // The populated Runs tab is the summary; its table row for Run 1 opens the
    // run detail on click.
    const row = await screen.findByText(/Run 1 · agent v1/);
    await user.click(row);

    // The row opens the designer-style RunDetail as its own full page: its
    // identity header names the ordinal + agent version and the run status.
    expect(await screen.findByText("Run 1")).toBeInTheDocument();
    expect(screen.getByText(/^agent v1/)).toBeInTheDocument();
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments/job-done/runs/rt1/ex1",
    );
  });

  it("keeps the collapsed chat's dot on while the builder waits on a question", async () => {
    const question = {
      state: "waiting_for_user",
      runtime: { available: true },
      blocking_input: {
        message_id: "q1",
        kind: "question_requested",
        prompt: "How strict?",
      },
      messages: [
        {
          message_id: "q1",
          role: "assistant",
          kind: "question",
          state: "completed",
          content: "How strict?",
          created_at: NOW,
          sequence: 1,
        },
      ],
      events: [],
    };
    window.localStorage.setItem("simEnv.chatPane.collapsed", "true");
    try {
      getHarnessJob.mockResolvedValue({
        ...COMPLETED_JOB,
        conversation: question,
      });
      const first = renderWorkspace(
        "/dashboard/simulate/environments/job-done",
      );
      expect(await screen.findByTestId("chat-split-busy")).toBeInTheDocument();
      first.unmount();

      // Same question, but the chat can't take an answer any more: no dot.
      getHarnessJob.mockResolvedValue({
        ...COMPLETED_JOB,
        conversation: { ...question, runtime: { available: false } },
      });
      renderWorkspace("/dashboard/simulate/environments/job-done");
      // The frozen chat says why it can't take messages; by then the state is in.
      expect(
        (await screen.findAllByText(/no saved workspace/i)).length,
      ).toBeGreaterThan(0);
      expect(screen.queryByTestId("chat-split-busy")).not.toBeInTheDocument();
    } finally {
      window.localStorage.removeItem("simEnv.chatPane.collapsed");
    }
  });

  it("keeps the collapsed chat's dot on while a nudge waits for an answer", async () => {
    const conversation = {
      state: "warm_idle",
      runtime: { available: true },
      messages: [
        {
          message_id: "m1",
          role: "system",
          kind: "status",
          state: "completed",
          content: "Agent v2 changed: prompt. Rebuild the environment?",
          payload: { nudge_id: "n1", nudge_target: "environment" },
          created_at: NOW,
          sequence: 1,
        },
      ],
      events: [],
    };
    const nudgesAre = (state) =>
      axios.get.mockImplementation((url) => {
        if (url.endsWith("/nudges/")) {
          return Promise.resolve({
            data: [
              {
                id: "n1",
                target: "environment",
                state,
                facts: {},
                card_message_id: "m1",
              },
            ],
          });
        }
        return Promise.reject(
          Object.assign(new Error("Not found"), { statusCode: 404 }),
        );
      });
    const job = {
      ...COMPLETED_JOB,
      versioning: { enabled: true, nudges_enabled: true },
      conversation,
    };
    window.localStorage.setItem("simEnv.chatPane.collapsed", "true");
    try {
      nudgesAre("pending");
      getHarnessJob.mockResolvedValue(job);
      const first = renderWorkspace(
        "/dashboard/simulate/environments/job-done",
      );
      expect(await screen.findByTestId("chat-split-busy")).toBeInTheDocument();
      first.unmount();

      // Skipped: nothing waits on the user any more.
      nudgesAre("answered_no");
      renderWorkspace("/dashboard/simulate/environments/job-done");
      // The card shows the skip once the list is in.
      expect(
        await screen.findByText("Skipped. The current version stays."),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("chat-split-busy")).not.toBeInTheDocument();
    } finally {
      window.localStorage.removeItem("simEnv.chatPane.collapsed");
    }
  });

  it("offers Stop for a rebuild waiting on an answer without saying the chat is working, and holds it while it stops", async () => {
    // The builder's question pauses the turn; its command stays delivered.
    const conversation = {
      state: "waiting_for_user",
      runtime: { available: true },
      blocking_input: { message_id: "q1", kind: "question_requested" },
      messages: [
        {
          message_id: "m1",
          role: "system",
          kind: "status",
          state: "completed",
          content: "Agent v2 changed: prompt. Rebuild the environment?",
          payload: { nudge_id: "n1", nudge_target: "environment" },
          created_at: NOW,
          sequence: 1,
        },
        {
          message_id: "u1",
          role: "user",
          kind: "message",
          state: "delivered",
          content: "Add a rule",
          created_at: NOW,
          sequence: 2,
        },
        {
          message_id: "q1",
          role: "assistant",
          kind: "question",
          state: "completed",
          content: "How strict?",
          created_at: NOW,
          sequence: 3,
        },
      ],
      events: [],
    };
    axios.get.mockImplementation((url) => {
      if (url.endsWith("/nudges/")) {
        return Promise.resolve({
          data: [
            {
              id: "n1",
              target: "environment",
              state: "queued",
              queued_behind_input: true,
              facts: {},
              card_message_id: "m1",
            },
          ],
        });
      }
      return Promise.reject(
        Object.assign(new Error("Not found"), { statusCode: 404 }),
      );
    });
    getHarnessJob.mockResolvedValue({
      ...COMPLETED_JOB,
      versioning: { enabled: true, nudges_enabled: true },
      conversation,
    });
    renderWorkspace("/dashboard/simulate/environments/job-done");
    expect(
      await screen.findByText("Waiting for your answer in chat"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
    expect(
      screen.getByText("Ask, correct, or steer what it builds"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("builder-console-stop-orbit"),
    ).not.toBeInTheDocument();

    axios.post.mockReturnValue(new Promise(() => {}));
    await userEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/job-done/nudges/n1/stop/",
      {},
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Stop" })).toBeDisabled(),
    );
  });

  it("renders the run detail as its own full page, without the workspace chrome", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);

    // Deep-link straight to a run: the run detail is the whole page, not a body
    // swapped inside the environment workspace.
    renderWorkspace("/dashboard/simulate/environments/job-done/runs/rt1/ex1");

    // The run detail is shown (its identity header names the ordinal + agent).
    expect(await screen.findByText("Run 1")).toBeInTheDocument();

    // ...and the environment-workspace chrome around it is gone: no tab rail and
    // no header "Run simulation" button. The run page owns the viewport.
    expect(
      screen.queryByRole("tab", { name: /Contract/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Run simulation/ }),
    ).not.toBeInTheDocument();
  });

  it("renders a run comparison as its own full page, with the workspace's environment", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      url.endsWith("/compare-runs/")
        ? Promise.resolve({ data: compareRunsResponse() })
        : base(url),
    );

    renderWorkspace(
      `/dashboard/simulate/environments/job-done/compare?runs=${RUN.a},${RUN.b},${RUN.c}`,
    );

    expect(await screen.findAllByTestId("compare-run-pill")).toHaveLength(3);
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/job-done/compare-runs/",
      expect.anything(),
    );
    expect(
      screen.queryByRole("tab", { name: /Contract/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Run simulation/ }),
    ).not.toBeInTheDocument();
  });

  it("shows no fixture world on a real harness env whose outputs are empty", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);

    renderWorkspace("/dashboard/simulate/environments/job-done");

    expect(
      await screen.findByText("Done Environment", { selector: "p" }),
    ).toBeInTheDocument();
    // The "Customer Support Line" fixture world (MOCK_WORLD) used to fill every
    // missing field on a real environment, so its tools, rules and description
    // rendered as this environment's own. With the overlay gone the sections are
    // empty, not invented.
    expect(screen.queryByText(/verify_identity/)).toBeNull();
    expect(screen.queryByText(/Goodwill credit is capped/)).toBeNull();
    expect(
      screen.queryByText(
        /A returns-and-orders phone line for a mid-size retailer/,
      ),
    ).toBeNull();
  });

  it("renders the Scenarios tab of an empty-world harness env without crashing", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);

    // The Add-scenarios drawer derives its candidate pool from the env's tools
    // and rules the moment the tab mounts. The overlay used to guarantee those
    // arrays existed; on a real env with an empty world they are absent, so the
    // pool derivation must tolerate it rather than throw.
    renderWorkspace("/dashboard/simulate/environments/job-done?tab=scenarios");

    expect(
      await screen.findByText("Done Environment", { selector: "p" }),
    ).toBeInTheDocument();
    // No fixture scenario content leaked in either.
    expect(screen.queryByText(/verify_identity/)).toBeNull();
  });

  // A versioned environment with three scenarios, whose runs go through the run plan.
  const mockPlannedRows = () => {
    const rows = SAMPLE_ROWS.slice(0, 3);
    getHarnessJob.mockResolvedValue({
      ...COMPLETED_JOB,
      scenarios: rows,
      versioning: { enabled: true },
    });
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation(async (url, config) => {
      if (url.endsWith("/scenarios/")) {
        return { data: queryScenarioFixture(config.params, rows) };
      }
      if (url.endsWith("/versions/")) {
        return { data: { agent: [], environment: [], suite: [] } };
      }
      if (url.endsWith("/named-suites/")) {
        return { data: { suites: [] } };
      }
      if (url.endsWith("/run-plan/")) {
        return {
          data: {
            runnable: true,
            warnings: [],
            blocked_tools: [],
            held_back: 0,
          },
        };
      }
      return base(url, config);
    });
  };

  it("brings a folded run plan back as it was from the header's Run", async () => {
    mockPlannedRows();
    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-done?tab=scenarios");
    const table = await screen.findByRole("table");
    const [, first, second] = within(table).getAllByRole("checkbox");
    await user.click(first);
    await user.click(second);
    await user.click(screen.getByText("Run selected", { selector: "button" }));
    const plan = await screen.findByRole("complementary", { name: "Run plan" });
    expect(
      await within(plan).findByText("Runs 2 selected scenarios."),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Collapse run plan" }));
    await user.click(screen.getByRole("tab", { name: /Overview/ }));
    await user.click(screen.getByRole("button", { name: /Run simulation/ }));
    await user.click(screen.getByRole("menuitem", { name: /^Run here/ }));
    expect(
      within(screen.getByRole("complementary", { name: "Run plan" })).getByText(
        "Runs 2 selected scenarios.",
      ),
    ).toBeVisible();
  });

  it("keeps checked scenarios available after cancelling the run plan", async () => {
    mockPlannedRows();
    const user = userEvent.setup();
    renderWorkspace("/dashboard/simulate/environments/job-done?tab=scenarios");

    const table = await screen.findByRole("table");
    const [, first, second] = within(table).getAllByRole("checkbox");
    await user.click(first);
    await user.click(second);
    const runSelection = () =>
      screen.getByText("Run selected", { selector: "button" });
    await user.click(runSelection());

    const plan = () =>
      screen.queryByRole("complementary", { name: "Run plan" });
    const dialog = within(
      await screen.findByRole("complementary", { name: "Run plan" }),
    );
    expect(await dialog.findByText("Runs 2 selected scenarios.")).toBeVisible();
    await user.click(dialog.getByTestId("run-seed"));
    // Browsers can commit Cancel's update at the portal (body) before the
    // same click reaches the document. jsdom otherwise batches past that point.
    document.body.addEventListener("click", () => flushSync(() => {}), {
      once: true,
    });
    await user.click(dialog.getByRole("button", { name: "Cancel" }));

    // The run plan slides away before it closes.
    await waitFor(() => expect(plan()).not.toBeInTheDocument());
    expect(first).toBeChecked();
    expect(second).toBeChecked();
    expect(runSelection()).toBeEnabled();

    await user.click(screen.getByText("Done Environment", { selector: "p" }));
    expect(first).not.toBeChecked();
    expect(second).not.toBeChecked();
  });

  it("hosts the build experience in place for a still-building job", async () => {
    getHarnessJob.mockResolvedValue(BUILDING_JOB);

    renderWorkspace("/dashboard/simulate/environments/job-build");

    // The workspace tabs render with the build strip above them, naming the
    // phase and step from the same ["harness-job", id] poll the env resolves from.
    const strip = await screen.findByTestId("build-strip");
    expect(strip).toHaveTextContent(
      "Building environment Building Environment · Writing the world · Generating environment · 2 of 12",
    );
    // A tab the build has not written yet waits for it.
    await userEvent
      .setup()
      .click(screen.getByRole("tab", { name: /Scenarios/ }));
    expect(
      await screen.findByTestId("tab-skeleton-scenarios"),
    ).toBeInTheDocument();
    // Run stays disabled until the job goes Live.
    expect(
      screen.getByRole("button", { name: /Run simulation/ }),
    ).toBeDisabled();
  });

  it("shows an approved design's request and its design steps in the build strip", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          name: "Refund desk",
          design: { requirements: "Handle disputed refunds." },
        },
      },
      conversation: {
        events: [{ kind: "tool_result", payload: { tool: "save_world" } }],
        messages: [],
      },
    });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    const strip = await screen.findByTestId("build-strip");
    expect(
      within(strip).getByText(
        "Requested environment: Handle disputed refunds.",
      ),
    ).toBeInTheDocument();
    expect(within(strip).getByText(/3 of 4/)).toBeInTheDocument();
    expect(
      within(strip).getByText("Now: Writing and proving scenarios"),
    ).toBeInTheDocument();
    expect(screen.queryByText(PIPELINE_CHECKS_COPY.heading)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Rename environment" }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Design progress")).not.toBeInTheDocument();
  });

  it("shows the design being drafted, not a build, until the person approves it", async () => {
    const proposal = {
      message_id: "q1",
      role: "assistant",
      kind: "question",
      payload: {
        prompt: "Approve this design for refund_desk?",
        options: [
          "Build this: Approve the design and start building",
          "Change something: Say what to change first",
        ],
        design_proposal: { one_liner: "Refund desk", records: ["orders"] },
      },
    };
    const job = (conversation) => ({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          name: "Refund desk",
          design: { requirements: "Handle disputed refunds." },
          source_review: { id: "review-1", state: "accepted", revision: 3 },
        },
      },
      status: { stage: "acquiring_source", created_at: NOW },
      conversation,
    });
    getHarnessJob.mockResolvedValue(
      job({
        events: [{ kind: "tool_result", payload: { tool: "read_source" } }],
        messages: [],
      }),
    );
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Drafting the design")).toBeInTheDocument();
    // Nothing is built yet, so the header cancels the design, not a build.
    expect(
      screen.getByRole("button", { name: /Cancel design/ }),
    ).toBeInTheDocument();
    // Without the backend's designing state the pill keeps today's "Building".
    expect(screen.queryByText("Designing")).toBeNull();
    expect(screen.queryByText(PIPELINE_CHECKS_COPY.heading)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
    cleanup();

    // A build tool ran, so it is building even without the approving reply.
    getHarnessJob.mockResolvedValue(
      job({
        events: [{ kind: "tool_result", payload: { tool: "create_schema" } }],
        messages: [proposal],
      }),
    );
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByTestId("build-strip")).toBeInTheDocument();
    expect(screen.queryByText("Drafting the design")).toBeNull();
    cleanup();

    getHarnessJob.mockResolvedValue(
      job({
        events: [],
        messages: [
          proposal,
          { role: "user", reply_to: "q1", content: "Build this" },
        ],
      }),
    );
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByTestId("build-strip")).toBeInTheDocument();
    expect(screen.queryByText("Drafting the design")).toBeNull();
    cleanup();

    // The backend's own designing stage decides it, whatever the conversation says.
    getHarnessJob.mockResolvedValue({
      ...job({
        events: [{ kind: "tool_result", payload: { tool: "save_world" } }],
        messages: [],
      }),
      status: { stage: "designing", created_at: NOW },
    });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Drafting the design")).toBeInTheDocument();
    expect(screen.getByText("Designing")).toBeInTheDocument();
    cleanup();
  });

  // A design's review now reports awaiting_approval; the old stage stays for build jobs.
  it.each([
    ["design", "awaiting_approval"],
    ["design", "awaiting_source_review"],
    ["build_job", "awaiting_source_review"],
  ])(
    "restores the parked %s source review (%s) before showing build progress",
    async (kind, stage) => {
      const reviewId = "review-1";
      getHarnessJob.mockResolvedValue({
        ...BUILDING_JOB,
        job: {
          ...BUILDING_JOB.job,
          metadata: {
            ...BUILDING_JOB.job.metadata,
            source_review: { id: reviewId, state: "reading", revision: 1 },
          },
        },
        status: { stage, created_at: NOW },
      });
      const fallback = axios.get.getMockImplementation();
      axios.get.mockImplementation((url) =>
        url === "/simulate/api/harness-source-reviews/review-1/"
          ? Promise.resolve({
              data: {
                id: reviewId,
                scope: { id: "job-build", kind },
                state: "reading",
                revision: 1,
                draft_digest: null,
                preview: {},
              },
            })
          : fallback(url),
      );

      renderWorkspace("/dashboard/simulate/environments/job-build");
      expect(await screen.findByText("Reading sources…")).toBeInTheDocument();
      expect(screen.getByText("Reading sources")).toBeInTheDocument();
      expect(screen.queryByText("Awaiting approval")).toBeNull();
      expect(screen.queryByText(PIPELINE_CHECKS_COPY.heading)).toBeNull();
      expect(
        screen.getByRole("button", { name: /Run simulation/ }),
      ).toBeDisabled();
    },
  );

  const POLICY_RULE_TITLE = "Responses must include “refund ID”";
  const SOURCED_REVIEWS = {
    reading: { state: "reading", draft_digest: null, preview: {} },
    adding: {
      state: "accepting",
      draft_digest: `sha256:${"b".repeat(64)}`,
      preview: { sources: [], diagnostics: [] },
    },
    accepted: {
      state: "accepted",
      draft_digest: `sha256:${"b".repeat(64)}`,
      preview: { sources: [], diagnostics: [] },
    },
    addFailed: {
      state: "ready",
      draft_digest: `sha256:${"b".repeat(64)}`,
      acceptance_error: "source_acceptance_failed",
      preview: { sources: [], diagnostics: [] },
    },
    read: {
      state: "ready",
      draft_digest: `sha256:${"b".repeat(64)}`,
      preview: {
        sources: [
          {
            pin: { source_id: "src_d1", role: "policy" },
            origin: { document_id: "d1" },
            filename: "policy.pdf",
            statements: [
              {
                statement_id: "src_d1:page:1:statement:1",
                page: 1,
                text: 'Always include "refund ID" in replies.',
                text_truncated: false,
              },
            ],
          },
        ],
        proposals: {
          policy_rules: [
            {
              rule_id: "src_d1:page:1:statement:1:rule",
              statement_id: "src_d1:page:1:statement:1",
              status: "supported",
              title: POLICY_RULE_TITLE,
            },
          ],
        },
        diagnostics: [],
      },
    },
    failed: {
      state: "needs_repair",
      draft_digest: `sha256:${"d".repeat(64)}`,
      preview: {
        sources: [],
        diagnostics: [
          {
            code: "source_no_extractable_text",
            severity: "blocking",
            span: { source_id: "src_d1" },
            message:
              "This PDF has no extractable text (it may be scanned images).",
          },
        ],
      },
    },
  };
  const SOURCED_BADGE = {
    reading: "Reading",
    read: "Read",
    failed: "Couldn't read",
  };

  const mockSourcedBuild = (
    agentReading,
    sourceState,
    { pending, approved, reviewError } = {},
  ) => {
    const jobStage = approved
      ? "awaiting_source_review"
      : agentReading
        ? "understanding_agent"
        : sourceState === "reading"
          ? "reading_sources"
          : sourceState === "failed"
            ? "source_read_failed"
            : "awaiting_approval";
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: {
            status: approved
              ? "approved"
              : agentReading
                ? "reading"
                : "awaiting_approval",
          },
          source_review: {
            id: "review-1",
            state: SOURCED_REVIEWS[sourceState].state,
            failed: sourceState === "failed",
            revision: 2,
          },
          review_sources: [
            {
              key: "document:d1",
              kind: "document",
              name: "policy.pdf",
              purpose: "policy",
            },
          ],
        },
      },
      status: {
        stage: jobStage,
        created_at: NOW,
      },
    });
    const fallback = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) => {
      if (url === "/simulate/api/harness-source-reviews/review-1/") {
        if (pending) return new Promise(() => {});
        if (reviewError) {
          return Promise.reject(
            Object.assign(new Error("Server error"), { statusCode: 500 }),
          );
        }
        return Promise.resolve({
          data: {
            id: "review-1",
            scope: {
              id: "job-build",
              kind: "build_job",
              schema_digest: `sha256:${"s".repeat(64)}`,
            },
            revision: 2,
            ...SOURCED_REVIEWS[sourceState],
          },
        });
      }
      if (url.endsWith("/design-review/"))
        return pending
          ? new Promise(() => {})
          : Promise.resolve({
              data: {
                status: "awaiting_approval",
                created_at: new Date().toISOString(),
                tables: [],
                tools: [],
                rules: [{ id: "r1", text: "Greet the caller." }],
                use_cases: [{ id: "u1", text: "Check an order." }],
                actors: [],
                unsupported: [],
                edits: [],
                brief: {},
                revision: "a".repeat(64),
              },
            });
      return fallback(url);
    });
  };

  it.each(["reading", "read", "failed"])(
    "shows the build view with the Sources section while the agent is read (sources %s)",
    async (sourceState) => {
      mockSourcedBuild(true, sourceState);
      renderWorkspace("/dashboard/simulate/environments/job-build");
      const strip = await screen.findByTestId("build-strip");
      expect(strip).toHaveTextContent("Reading the agent");
      expect(screen.getAllByText("Reading the agent").length).toBeGreaterThan(
        0,
      );
      // The build screen folds Sources to one line; the files show once opened.
      expect(
        await screen.findByText(
          `1 ${SOURCED_BADGE[sourceState].toLowerCase()}`,
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText("policy.pdf")).toBeNull();
      const sourcesToggle = screen.getByRole("button", { name: /^Sources/ });
      expect(
        strip.compareDocumentPosition(sourcesToggle) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      fireEvent.click(sourcesToggle);
      expect(screen.getByText("policy.pdf")).toBeInTheDocument();
      expect(screen.queryByText("Review the design")).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Approve and build" }),
      ).toBeNull();
    },
  );

  it("shows Reading sources (never Awaiting approval), pending policy summary, and matching builder chat while sources are reading", async () => {
    mockSourcedBuild(false, "reading");
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Review the design")).toBeInTheDocument();
    expect(await screen.findByText("Greet the caller.")).toBeInTheDocument();
    expect(await screen.findByText("Reading")).toBeInTheDocument();
    expect(screen.getByText("policy.pdf")).toBeInTheDocument();
    expect(screen.getByText("Reading sources")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(
      screen.getByText(/1 rule from the agent \(policy rules pending\)/i),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText(/Reading your sources\. You can approve/i).length,
    ).toBeGreaterThan(0);
    expect(
      screen.queryByText("The builder takes changes once you approve the design."),
    ).toBeNull();
    expect(screen.queryByTestId("build-strip")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
    expect(screen.queryByText(PIPELINE_CHECKS_COPY.heading)).toBeNull();
  });

  it("shows Source failed with specific reason, Try again and Remove, and returns to Awaiting approval once removed", async () => {
    mockSourcedBuild(false, "failed");
    axios.post.mockReset();
    axios.post.mockResolvedValue({ data: {} });
    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );
    expect(await screen.findByText("Review the design")).toBeInTheDocument();
    expect(await screen.findByText("Couldn't read")).toBeInTheDocument();
    expect(screen.getByText("Source failed")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(
      screen.getByText(
        "This PDF has no extractable text (it may be scanned images).",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Review the file and prepare it again."),
    ).toBeNull();
    expect(
      screen.getAllByText(/A source couldn't be read\. Try again or remove it/i)
        .length,
    ).toBeGreaterThan(0);
    expect(
      screen.queryByText("The builder takes changes once you approve the design."),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();

    // Removing the failed source returns to agent-only Awaiting approval with Approve enabled.
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: { status: "awaiting_approval" },
        },
      },
      status: { stage: "awaiting_approval", created_at: NOW },
    });
    fireEvent.click(screen.getByRole("button", { name: "Remove policy.pdf" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove source" }));
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/api/harness-environments/job-build/design-review/sources/remove/",
        { key: "document:d1" },
      ),
    );
    await act(async () => {
      await client.refetchQueries({ queryKey: ["harness-job", "job-build"] });
    });
    expect(await screen.findByText("Awaiting approval")).toBeInTheDocument();
    expect(screen.queryByText("Source failed")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
    expect(
      screen.getAllByText(
        "The builder takes changes once you approve the design.",
      ).length,
    ).toBeGreaterThan(0);
  });

  it("shows policy rules and enables Approve and build with Awaiting approval without reload when reading finishes", async () => {
    mockSourcedBuild(false, "reading");
    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );
    expect(await screen.findByText("Reading sources")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();

    // Simulate background source read succeeding without reloading the page.
    mockSourcedBuild(false, "read");
    await act(async () => {
      await client.refetchQueries({
        queryKey: ["harness-source-review", "review-1"],
      });
    });

    expect(await screen.findByText(POLICY_RULE_TITLE)).toBeInTheDocument();
    expect(await screen.findByText("Awaiting approval")).toBeInTheDocument();
    expect(screen.queryByText("Reading sources")).toBeNull();
    expect(
      screen.getByText(/1 agent rule · 1 policy rule · 1 use case/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
    expect(
      screen.getAllByText(
        "The builder takes changes once you approve the design.",
      ).length,
    ).toBeGreaterThan(0);
  });

  it("shows Applying changes (never Reading sources or Awaiting approval) immediately when applying source fixes until settled", async () => {
    const privateReview = {
      id: "review-1",
      revision: 2,
      state: "needs_repair",
      draft_digest: `sha256:${"b".repeat(64)}`,
      scope: {
        id: "job-build",
        kind: "build_job",
        schema_digest: `sha256:${"s".repeat(64)}`,
      },
      preview: {
        sources: [
          {
            pin: { source_id: "src_d1", role: "policy" },
            origin: { document_id: "d1" },
            filename: "policy.pdf",
            statements: [
              {
                statement_id: "src_d1:page:1:statement:1",
                page: 1,
                text: "Contact alice@example.com for escalations.",
                text_truncated: false,
              },
            ],
          },
        ],
        diagnostics: [
          {
            code: "source_privacy_unresolved",
            severity: "blocking",
            span: { source_id: "src_d1", page: 1 },
          },
        ],
      },
    };
    let currentSourceReview = privateReview;
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: { status: "awaiting_approval" },
          source_review: {
            id: "review-1",
            state: "needs_repair",
            failed: false,
            applying: false,
            revision: 2,
          },
          review_sources: [
            {
              key: "document:d1",
              kind: "document",
              name: "policy.pdf",
              purpose: "policy",
            },
          ],
        },
      },
      status: { stage: "source_needs_repair", created_at: NOW },
    });
    const fallbackGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) => {
      if (url === "/simulate/api/harness-source-reviews/review-1/") {
        return Promise.resolve({ data: currentSourceReview });
      }
      if (url.endsWith("/design-review/")) {
        return Promise.resolve({
          data: {
            status: "awaiting_approval",
            created_at: new Date().toISOString(),
            tables: [],
            tools: [],
            rules: [{ id: "r1", text: "Greet the caller." }],
            use_cases: [{ id: "u1", text: "Check an order." }],
            actors: [],
            unsupported: [],
            edits: [],
            brief: {},
            revision: "a".repeat(64),
          },
        });
      }
      return fallbackGet(url);
    });
    let resolveReprepare;
    axios.post.mockImplementationOnce(
      () => new Promise((resolve) => (resolveReprepare = resolve)),
    );

    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );
    expect(await screen.findByText("Needs review")).toBeInTheDocument();
    const applyBtn = await screen.findByRole("button", { name: "Apply 1 fix" });
    fireEvent.click(applyBtn);

    // Immediately on click (before HTTP resolves), header & chat flip to Applying changes.
    expect(await screen.findByText("Applying changes")).toBeInTheDocument();
    expect(screen.queryByText("Reading sources")).toBeNull();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(
      screen.getAllByText(
        "Applying your changes to the sources. You can approve the design once this finishes.",
      ).length,
    ).toBeGreaterThan(0);

    // Server enters reading with previous preview preserved.
    currentSourceReview = {
      ...privateReview,
      state: "reading",
      revision: 3,
    };
    await act(async () => {
      resolveReprepare({ data: currentSourceReview });
    });
    expect(await screen.findByText("Applying")).toBeInTheDocument();
    expect(screen.getByText("Applying changes")).toBeInTheDocument();
    expect(screen.queryByText("Reading sources")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();

    // Once reprepare finishes into ready, flips cleanly to Awaiting approval.
    currentSourceReview = {
      ...privateReview,
      ...SOURCED_REVIEWS.read,
      revision: 4,
    };
    await act(async () => {
      await client.refetchQueries({
        queryKey: ["harness-source-review", "review-1"],
      });
    });
    expect(await screen.findByText("Awaiting approval")).toBeInTheDocument();
    expect(screen.queryByText("Applying changes")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
  });

  it("shows Couldn't load sources (never Source failed) when fetching the source review fails in design review or standalone review", async () => {
    // Design review with sources: GET /harness-source-reviews/review-1/ fails.
    mockSourcedBuild(false, "read", { reviewError: true });
    const designView = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );
    expect(
      await screen.findByText("Couldn't load sources"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Source failed")).toBeNull();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(
      screen.getAllByText(
        "The sources couldn't be loaded. Retry under Sources before approving the design.",
      ).length,
    ).toBeGreaterThan(0);
    designView.unmount();

    // Standalone source review: GET /harness-source-reviews/review-1/ fails.
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          name: "Agent build",
          source_review: { id: "review-1", state: "ready", revision: 1 },
        },
      },
      status: { stage: "awaiting_source_review", created_at: NOW },
    });
    const fallback = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) => {
      if (url === "/simulate/api/harness-source-reviews/review-1/") {
        return Promise.reject(
          Object.assign(new Error("Server error"), { statusCode: 500 }),
        );
      }
      return fallback(url);
    });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(
      await screen.findByText("Couldn't load sources"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Source failed")).toBeNull();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(
      screen.getByText(
        "The sources couldn't be loaded. Retry beside this conversation to continue.",
      ),
    ).toBeInTheDocument();
  });

  it("goes straight to the build view once the design is approved, with the sources being added", async () => {
    mockSourcedBuild(false, "adding", { approved: true });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    // The build screen folds Sources to one line; the file shows once opened.
    expect(await screen.findByText("1 adding")).toBeInTheDocument();
    expect(screen.getByText("Adding sources")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(
      screen.getAllByText(
        "Approved. The sources are being added before the build starts.",
      ).length,
    ).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: /^Sources/ }));
    expect(screen.getByText("policy.pdf")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Remove/ })).toBeNull();
    expect(screen.queryByText("Review the design")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Approve and build" }),
    ).toBeNull();
  });

  it("keeps unmatched batch failure alerts visible alongside row-matched failures on multi-source builds", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: { status: "awaiting_approval" },
          source_review: {
            id: "review-1",
            state: "needs_repair",
            failed: true,
            revision: 2,
          },
          review_sources: [
            {
              key: "document:d1",
              kind: "document",
              name: "policy.pdf",
              purpose: "policy",
            },
            {
              key: "document:d2",
              kind: "document",
              name: "faq.txt",
              purpose: "reference",
            },
          ],
        },
      },
      status: { stage: "source_read_failed", created_at: NOW },
    });
    const fallback = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) => {
      if (url.endsWith("/design-review/"))
        return Promise.resolve({
          data: {
            status: "awaiting_approval",
            created_at: new Date().toISOString(),
            tables: [],
            tools: [],
            rules: [{ id: "r1", text: "Greet the caller." }],
            use_cases: [{ id: "u1", text: "Check an order." }],
            actors: [],
            unsupported: [],
            edits: [],
            brief: {},
            revision: "a".repeat(64),
          },
        });
      if (url.includes("/harness-source-reviews/review-1/"))
        return Promise.resolve({
          data: {
            id: "review-1",
            revision: 2,
            state: "needs_repair",
            draft_digest: `sha256:${"d".repeat(64)}`,
            scope: {
              kind: "build_job",
              id: "job-build",
              schema_digest: "sha256:s1",
            },
            preview: {
              sources: [
                {
                  pin: { source_id: "src_d2", role: "reference" },
                  origin: { document_id: "d2" },
                  filename: "faq.txt",
                  statements: [],
                },
              ],
              diagnostics: [
                {
                  code: "source_parse_failed",
                  severity: "blocking",
                  span: { source_id: "src_d1" },
                  message: "Password-protected PDFs can't be read.",
                },
                {
                  code: "source_limit_exceeded",
                  severity: "blocking",
                  span: {},
                  message: "Total source size exceeds the build limit.",
                },
              ],
            },
          },
        });
      return fallback(url);
    });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Source failed")).toBeInTheDocument();
    expect(
      await screen.findByText("Total source size exceeds the build limit."),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText("Password-protected PDFs can't be read."),
    ).toHaveLength(1);
  });

  it("does not show Awaiting approval on awaiting_source_review when no source review id is present", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          name: "Agent build",
        },
      },
      status: { stage: "awaiting_source_review", created_at: NOW },
    });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Building")).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
  });

  it("brings the review back with its retry when the approved sources couldn't be added", async () => {
    mockSourcedBuild(false, "addFailed", { approved: true });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Review the design")).toBeInTheDocument();
    expect(
      await screen.findByRole("button", { name: "Approve and build" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Approved. The build is running from this design."),
    ).toBeNull();
    expect(
      screen.getAllByText("The sources could not be added. Try again."),
    ).toHaveLength(1);
  });

  it("stays on the build view while an accepted source review hands off to the build", async () => {
    mockSourcedBuild(false, "accepted", { approved: true });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("1 added")).toBeInTheDocument();
    expect(screen.queryByText("Review the design")).toBeNull();
  });

  it("falls back to the review page instead of sticking on adding when the source review lookup fails", async () => {
    mockSourcedBuild(false, "adding", { approved: true, reviewError: true });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    expect(await screen.findByText("Review the design")).toBeInTheDocument();
    expect(screen.queryByText("Adding the sources")).toBeNull();
  });

  it("shows the same loading as a build without sources while the review loads", async () => {
    mockSourcedBuild(false, "read", { pending: true });
    renderWorkspace("/dashboard/simulate/environments/job-build");
    await waitFor(() =>
      expect(screen.queryByText("Review the design")).toBeNull(),
    );
    expect(screen.queryByTestId("build-strip")).toBeNull();
  });

  it("keeps the build strip while an agent build without sources is read", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: { status: "reading" },
          source_review: { id: "review-1", state: "reading", revision: 1 },
        },
      },
      status: { stage: "understanding_agent", created_at: NOW },
    });

    renderWorkspace("/dashboard/simulate/environments/job-build");

    expect(await screen.findByTestId("build-strip")).toHaveTextContent(
      "Reading the agent",
    );
    expect(screen.queryByText("Review the design")).toBeNull();
    expect(screen.queryByTestId("design-reading")).toBeNull();
  });

  it("opens the plain design review for an agent build without sources", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: { status: "awaiting_approval" },
          source_review: { id: "review-1", state: "accepted", revision: 1 },
        },
      },
      status: { stage: "awaiting_approval", created_at: NOW },
    });
    const fallback = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      url.endsWith("/design-review/")
        ? Promise.resolve({
            data: {
              status: "awaiting_approval",
              created_at: new Date().toISOString(),
              tables: [],
              tools: [],
              rules: [{ id: "r1", text: "Greet the caller." }],
              use_cases: [{ id: "u1", text: "Check an order." }],
              actors: [],
              unsupported: [],
              edits: [],
              brief: {},
              revision: "a".repeat(64),
            },
          })
        : fallback(url),
    );

    renderWorkspace("/dashboard/simulate/environments/job-build");

    expect(await screen.findByText("Review the design")).toBeInTheDocument();
    expect(await screen.findByText("Greet the caller.")).toBeInTheDocument();
    expect(screen.queryByText(/Read alongside the agent/)).toBeNull();
    expect(screen.queryByText("Reading sources")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
  });

  it("keeps the build layout but freezes it on a terminal-failed job", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: { ...BUILDING_JOB.job, job_id: "job-failed" },
      status: {
        stage: "failed",
        created_at: NOW,
        failure: {
          domain: "infrastructure",
          stage: "understanding_agent",
          code: "sandbox_launch_failed",
          message: "Sandbox launch failed",
          person_message: "The build can be retried now.",
        },
      },
    });

    renderWorkspace("/dashboard/simulate/environments/job-failed");

    // The header pill and the stop strip both read Build stopped (not Building),
    // and an infrastructure failure reads as ours, not the agent's.
    const strip = await screen.findByTestId("build-stop-strip");
    expect(strip).toHaveAttribute("data-case", "ours");
    expect(screen.getAllByText(BUILD_STOPPED_COPY.badge)).toHaveLength(2);
    expect(screen.queryByText("Building")).toBeNull();
    expect(strip).toHaveTextContent(BUILD_STOPPED_COPY.sentence.ours);
    expect(strip).toHaveTextContent("Stopped at Understanding agent");
    expect(screen.queryByText("Environment is still being built")).toBeNull();
    expect(screen.queryByText(/The build is running\./)).toBeNull();
    expect(
      screen.getAllByText("Build stopped. Retry the build to continue.").length,
    ).toBeGreaterThan(0);
  });

  it("holds composer submission with 'Chat opens when the build finishes.' during a running build", async () => {
    const user = userEvent.setup();
    axios.post.mockClear();
    enqueueSnackbar.mockClear();
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      status: { stage: "generating_environment", created_at: NOW },
    });

    renderWorkspace("/dashboard/simulate/environments/job-build");

    const composer = await screen.findByPlaceholderText(
      "Chat opens when the build finishes.",
    );
    await user.type(composer, "change the prompt{Enter}");
    expect(axios.post).not.toHaveBeenCalled();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Chat opens when the build finishes.",
      { variant: "info" },
    );
    expect(composer).toHaveValue("change the prompt");
  });

  it("says a build whose held check failed never started, and offers no retry", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: { ...BUILDING_JOB.job, job_id: "job-held-failed" },
      status: {
        stage: "failed",
        created_at: NOW,
        failure: {
          stage: "waiting_for_agent_check",
          code: "credentials_rejected",
          message:
            "This version failed its check: Rejected by the provider: VAPI_API_KEY",
        },
      },
    });

    renderWorkspace("/dashboard/simulate/environments/job-held-failed");

    const strip = await screen.findByTestId("build-stop-strip");
    expect(strip).toHaveTextContent(
      "Never started: the agent version failed its check",
    );
    expect(strip).not.toHaveTextContent("Stopped at Understanding agent");
    expect(
      screen.getAllByText(
        "Build stopped before it started. Build again from the agent to continue.",
      ).length,
    ).toBeGreaterThan(0);
    expect(
      screen.queryByText("Build stopped. Retry the build to continue."),
    ).toBeNull();
  });

  it("tells the builder panel a held build has not started", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        job_id: "job-held",
        metadata: {
          ...BUILDING_JOB.job.metadata,
          agent_check_hold: { agent_version_id: "v2", version_label: "v2" },
        },
      },
      status: { stage: "waiting_for_agent_check", created_at: NOW },
    });

    renderWorkspace("/dashboard/simulate/environments/job-held");

    expect(
      await screen.findByText("Waiting for v2's check before the build starts"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "The build starts once the agent version's check passes. Once the environment is built, you can ask the builder for changes here.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/The build is running\./)).toBeNull();
  });

  it("keeps the build strip through the release checks", async () => {
    getHarnessJob.mockResolvedValue({
      ...BUILDING_JOB,
      status: { stage: "connecting_agent", created_at: NOW },
    });

    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );

    expect(await screen.findByTestId("build-strip")).toHaveTextContent(
      "Connecting agent · 8 of 12",
    );

    await pushJobUpdate(client, {
      ...BUILDING_JOB,
      status: { stage: "running", created_at: NOW },
    });
    await waitFor(() =>
      expect(screen.getByTestId("build-strip")).toHaveTextContent(
        "Running · 9 of 12",
      ),
    );

    await pushJobUpdate(client, {
      ...BUILDING_JOB,
      status: { stage: "grading", created_at: NOW },
    });
    await waitFor(() =>
      expect(screen.getByTestId("build-strip")).toHaveTextContent(
        "Grading · 10 of 12",
      ),
    );
    const runButtons = screen.getAllByRole("button", {
      name: /Run simulation/,
    });
    expect(runButtons.length).toBeGreaterThan(0);
    runButtons.forEach((button) => expect(button).toBeDisabled());
  });

  it("swaps the build experience for the workspace in place when the job completes", async () => {
    getHarnessJob.mockResolvedValue(BUILDING_JOB);
    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );

    expect(await screen.findByTestId("build-strip")).toBeInTheDocument();
    expect(useEnvironmentsStore.getState().byEnv["job-build"]).toBeUndefined();

    await pushJobUpdate(client, {
      ...BUILDING_JOB,
      status: { stage: "completed", created_at: NOW },
      platform: { run_test_id: "rt2", test_execution_id: "ex2" },
      scenarios: [JOB_SCENARIO],
    });
    await waitFor(() =>
      expect(
        screen
          .getAllByRole("button", { name: /Run simulation/ })
          .find((button) => button.getAttribute("aria-haspopup") === "menu"),
      ).toBeEnabled(),
    );
    expect(screen.queryByTestId("build-strip")).toBeNull();
    // Env state is seeded now (from the completed job), not before.
    expect(useEnvironmentsStore.getState().byEnv["job-build"]).toBeDefined();
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/simulate/environments/job-build",
    );
  });

  it("keeps a draft typed while awaiting approval once the environment goes live", async () => {
    const user = userEvent.setup();
    const AWAITING_JOB = {
      ...BUILDING_JOB,
      job: {
        ...BUILDING_JOB.job,
        metadata: {
          ...BUILDING_JOB.job.metadata,
          design_review: { status: "awaiting_approval" },
          source_review: { id: "review-1", state: "accepted", revision: 1 },
        },
      },
      status: { stage: "awaiting_approval", created_at: NOW },
    };
    const LIVE_JOB = {
      ...AWAITING_JOB,
      job: {
        ...AWAITING_JOB.job,
        metadata: {
          ...AWAITING_JOB.job.metadata,
          design_review: { status: "approved" },
        },
      },
      status: { stage: "completed", created_at: NOW },
      platform: { run_test_id: "rt2", test_execution_id: "ex2" },
      scenarios: [JOB_SCENARIO],
    };
    let currentJob = AWAITING_JOB;
    getHarnessJob.mockImplementation(() => Promise.resolve(currentJob));
    const fallback = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      url.endsWith("/design-review/")
        ? Promise.resolve({
            data: {
              status: "awaiting_approval",
              created_at: new Date().toISOString(),
              tables: [],
              tools: [],
              rules: [{ id: "r1", text: "Greet the caller." }],
              use_cases: [{ id: "u1", text: "Check an order." }],
              actors: [],
              unsupported: [],
              edits: [],
              brief: {},
              revision: "a".repeat(64),
            },
          })
        : fallback(url),
    );

    const { client } = renderWorkspace(
      "/dashboard/simulate/environments/job-build",
    );

    expect(await screen.findByText("Greet the caller.")).toBeInTheDocument();
    const awaitingComposer = await screen.findByPlaceholderText(
      REVIEW_COPY.chatBlocked,
    );
    await user.type(awaitingComposer, "add a refund rule");
    expect(awaitingComposer).toHaveValue("add a refund rule");

    currentJob = LIVE_JOB;
    await act(() =>
      client.invalidateQueries({ queryKey: ["harness-job", "job-build"] }),
    );

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Run simulation/ }),
      ).toBeEnabled(),
    );
    expect(screen.queryByText("Review the design")).toBeNull();
    expect(screen.queryByPlaceholderText(REVIEW_COPY.chatBlocked)).toBeNull();
    expect(screen.getByPlaceholderText(CONSOLE_COPY.placeholder)).toHaveValue(
      "add a refund rule",
    );
  });

  it("locks a template-seeded env: no overflow, Fork to edit on Overview", async () => {
    seedClientEnv(TEMPLATE, seedFromTemplate(TEMPLATE, NOW));

    renderWorkspace("/dashboard/simulate/environments/env-1");

    expect(
      await screen.findByText("Refund Copilot", { selector: "p" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    expect(
      screen.getByRole("button", { name: /Fork to edit/ }),
    ).toBeInTheDocument();
  });

  // Fork is temporarily commented out in ForkMenu — re-enable this with it.
  it.skip("forks an unlocked env into a new id and navigates to it", async () => {
    seedClientEnv(TEMPLATE, {
      ...emptyEnvState(),
      agent: { name: "Support agent" },
      scenarios: [{ id: "s1" }],
    });
    const user = userEvent.setup();

    renderWorkspace("/dashboard/simulate/environments/env-1");

    await screen.findByText("Refund Copilot", { selector: "p" });
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(screen.getByText("Fork environment"));

    const ids = Object.keys(useEnvironmentsStore.getState().workspaceEnvs);
    const forkId = ids.find((id) => id.startsWith("env-1-fork-"));
    expect(forkId).toBeTruthy();
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/simulate/environments/${forkId}`,
    );
  });
});

describe("EnvironmentWorkspace history links", () => {
  const version = (id, label) => ({
    id,
    label,
    status: "active",
    is_default: true,
    created_at: NOW,
  });

  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    resetEnvironmentsStore();
    clearScenarioSelection();
    getHarnessJob.mockReset();
    getHarnessJob.mockResolvedValue({
      ...COMPLETED_JOB,
      versioning: { enabled: true },
    });
    axios.get.mockReset();
    axios.get.mockImplementation((url) => {
      if (url.endsWith("/versions/")) {
        return Promise.resolve({
          data: {
            agent: [version("a1", "v4")],
            environment: [version("e1", "v2")],
            suite: [version("s1", "v3")],
          },
        });
      }
      if (/\/harness-environments\/job-done\/$/.test(url)) {
        return Promise.resolve({ data: DETAIL_NOT_AUTHORED });
      }
      return Promise.reject(
        Object.assign(new Error("Not found"), { statusCode: 404 }),
      );
    });
  });

  it("opens History on the version the bar names", async () => {
    renderWorkspace("/dashboard/simulate/environments/job-done");
    await userEvent.click(
      await screen.findByRole("button", { name: /scenarios v3/ }),
    );
    expect(
      await screen.findByRole("button", { name: "Scenarios" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("opens History on environment versions from the header", async () => {
    renderWorkspace(
      "/dashboard/simulate/environments/job-done?tab=versions&kind=agent",
    );
    await userEvent.click(
      await screen.findByRole("button", { name: /env v2/i }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "See full history" }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Environment" }),
      ).toHaveAttribute("aria-pressed", "true"),
    );
  });
});

describe("EnvironmentWorkspace unsaved changes", () => {
  const DRAFT = {
    id: "ed",
    status: "draft",
    parent_id: "e1",
    stale: false,
    revision: 1,
    last_edited_by: { id: "u1", name: "Asha" },
    updated_at: NOW,
    parent_label: "v1",
    default_label: "v1",
    changes: { tools: 1, rules: 0, sub_goals: 0, world_files: 0 },
  };
  const VERSIONED = { ...COMPLETED_JOB, versioning: { enabled: true } };
  const conversationIn = (state, extra = {}) => ({
    conversation_id: "c-drafts",
    state,
    runtime: { available: true },
    messages: [],
    events: [],
    ...extra,
  });
  const asked = {
    message_id: "q1",
    role: "assistant",
    kind: "question",
    state: "completed",
    content: "How strict?",
    created_at: NOW,
    sequence: 1,
  };
  // The command that started the turn stays "delivered" until the turn completes.
  const command = (state) => ({
    message_id: "m0",
    role: "user",
    kind: "message",
    state,
    content: "Tighten the rules",
    created_at: NOW,
    sequence: 0,
  });
  const reply = (state) => ({
    message_id: "a1",
    role: "user",
    reply_to: "q1",
    state,
    content: "Strict",
    created_at: NOW,
    sequence: 2,
  });
  const pausedOn = (commandState, ...replies) =>
    conversationIn("waiting_for_user", {
      blocking_input: {
        message_id: "q1",
        kind: "question_requested",
        prompt: "How strict?",
      },
      messages: [command(commandState), asked, ...replies],
    });
  const questionIn = (...replies) => pausedOn("delivered", ...replies);
  const draftReads = () =>
    axios.get.mock.calls.filter(([url]) => url.endsWith("/drafts/")).length;
  const serve = (drafts) =>
    axios.get.mockImplementation((url) => {
      if (url.endsWith("/drafts/")) return Promise.resolve({ data: drafts });
      if (url.endsWith("/versions/")) {
        return Promise.resolve({
          data: { agent: [], environment: [], suite: [] },
        });
      }
      if (url.endsWith("/nudges/")) return Promise.resolve({ data: [] });
      if (/\/harness-environments\/job-done\/$/.test(url)) {
        return Promise.resolve({ data: DETAIL_NOT_AUTHORED });
      }
      return Promise.reject(
        Object.assign(new Error("Not found"), { statusCode: 404 }),
      );
    });
  // Saving starts from the bar's Review and save, which the holds grey out.
  const saveButton = () =>
    screen.findByRole("button", { name: "Review and save" });

  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    resetEnvironmentsStore();
    clearScenarioSelection();
    getHarnessJob.mockReset();
    axios.get.mockReset();
    serve({ environment: DRAFT, suite: null, set_aside: [] });
  });

  it("shows the unsaved edits in the version bar while drafts are open", async () => {
    getHarnessJob.mockResolvedValue(VERSIONED);
    renderWorkspace("/dashboard/simulate/environments/job-done");
    const bar = await screen.findByTestId("draft-bar");
    // The bar sits in the version bar, after the pairing it describes.
    expect(bar.parentElement).toHaveTextContent(/Agent .*scenarios?/);
    expect(await saveButton()).toBeEnabled();
  });

  it("opens the review of the changes from the bar", async () => {
    getHarnessJob.mockResolvedValue(VERSIONED);
    renderWorkspace("/dashboard/simulate/environments/job-done");
    await userEvent.click(
      await screen.findByRole("button", { name: "Review and save" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Review changes" }),
    ).toBeInTheDocument();
  });

  it("brings the run plan back when a review opened over it closes", async () => {
    const user = userEvent.setup();
    getHarnessJob.mockResolvedValue(VERSIONED);
    renderWorkspace("/dashboard/simulate/environments/job-done");
    await saveButton();
    await user.click(screen.getByRole("button", { name: /Run simulation/ }));
    await user.click(screen.getByRole("menuitem", { name: /^Run here/ }));
    await screen.findByRole("complementary", { name: "Run plan" });
    await user.click(screen.getByRole("button", { name: "Review and save" }));
    const review = await screen.findByRole("dialog", {
      name: "Review changes",
    });
    expect(
      screen.getByRole("button", { name: "Expand run plan" }),
    ).toBeInTheDocument();
    expect(review).toBeInTheDocument();
    // The review's own Close, not the folded plan's.
    await user.click(
      screen
        .getAllByRole("button", { name: "Close" })
        .find((one) => !one.closest('[aria-label="Run plan"]')),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Expand run plan" }),
      ).toBeNull(),
    );
  });

  it("shows no bar without drafts", async () => {
    serve({ environment: null, suite: null, set_aside: [] });
    getHarnessJob.mockResolvedValue(VERSIONED);
    renderWorkspace("/dashboard/simulate/environments/job-done");
    await screen.findByText(/^\d+ scenarios?$/);
    await waitFor(() =>
      expect(
        axios.get.mock.calls.some(([url]) => url.endsWith("/drafts/")),
      ).toBe(true),
    );
    expect(screen.queryByTestId("draft-bar")).toBeNull();
  });

  it.each([
    ["the builder is working", conversationIn("responding")],
    ["an answer is queued", questionIn(reply("queued"))],
    ["an answer is delivered", questionIn(reply("delivered"))],
  ])("keeps Save off while %s", async (_, conversation) => {
    getHarnessJob.mockResolvedValue({ ...VERSIONED, conversation });
    renderWorkspace("/dashboard/simulate/environments/job-done");
    expect(
      await screen.findByText("Chat is working; save when it finishes"),
    ).toBeVisible();
    expect(await saveButton()).toBeDisabled();
  });

  it("holds Save and Discard while a rebuild is queued, and offers Stop in the composer", async () => {
    serve({ environment: DRAFT, suite: null, set_aside: [] });
    const drafts = axios.get.getMockImplementation();
    axios.get.mockImplementation((url) =>
      url.endsWith("/nudges/")
        ? Promise.resolve({
            data: [
              {
                id: "n1",
                target: "environment",
                state: "queued",
                can_stop: true,
                facts: {},
              },
            ],
          })
        : drafts(url),
    );
    getHarnessJob.mockResolvedValue({
      ...VERSIONED,
      conversation: conversationIn("warm_idle"),
    });
    renderWorkspace("/dashboard/simulate/environments/job-done");
    const reason = "An update is running; try again when it finishes";
    expect(await screen.findByText(reason)).toBeVisible();
    expect(await saveButton()).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Discard" }),
    ).toHaveAccessibleDescription(reason);
    expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled();
  });

  it("offers Save as soon as the builder asks a question", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getHarnessJob.mockResolvedValue({
        ...VERSIONED,
        conversation: conversationIn("responding"),
      });
      const { client } = renderWorkspace(
        "/dashboard/simulate/environments/job-done",
      );
      await waitFor(async () => expect(await saveButton()).toBeDisabled());

      await pushJobUpdate(client, {
        ...VERSIONED,
        conversation: questionIn(),
      });
      expect(
        (await screen.findAllByText("How strict?")).length,
      ).toBeGreaterThan(0);
      expect(await saveButton()).toBeEnabled();
      expect(
        screen.queryByText("Chat is working; save when it finishes"),
      ).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps Save off while a turn that ends on an open question saves", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getHarnessJob.mockResolvedValue({
        ...VERSIONED,
        conversation: questionIn(),
      });
      const { client } = renderWorkspace(
        "/dashboard/simulate/environments/job-done",
      );
      await waitFor(async () => expect(await saveButton()).toBeEnabled());

      // The turn completes with its question still unanswered.
      await pushJobUpdate(client, {
        ...VERSIONED,
        conversation: pausedOn("completed"),
      });
      await waitFor(async () => expect(await saveButton()).toBeDisabled());
      const reads = draftReads();

      await act(() => vi.advanceTimersByTimeAsync(SAVE_GRACE_MS));
      await waitFor(async () => expect(await saveButton()).toBeEnabled());
      expect(draftReads()).toBeGreaterThan(reads);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps Save off until a finished turn's save has had time to land", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getHarnessJob.mockResolvedValue({
        ...VERSIONED,
        conversation: conversationIn("responding"),
      });
      const { client } = renderWorkspace(
        "/dashboard/simulate/environments/job-done",
      );
      await waitFor(async () => expect(await saveButton()).toBeDisabled());

      // The turn ends: chat is idle, but its save may still be landing.
      await pushJobUpdate(client, {
        ...VERSIONED,
        conversation: conversationIn("idle"),
      });
      await waitFor(() =>
        expect(getHarnessJob.mock.results.length).toBeGreaterThan(1),
      );
      expect(await saveButton()).toBeDisabled();

      await act(() => vi.advanceTimersByTimeAsync(SAVE_GRACE_MS));
      await waitFor(async () => expect(await saveButton()).toBeEnabled());
    } finally {
      vi.useRealTimers();
    }
  });

  it("offers Save after a turn ends with its acked answer still delivered", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getHarnessJob.mockResolvedValue({
        ...VERSIONED,
        conversation: conversationIn("responding", {
          messages: [command("delivered"), asked, reply("delivered")],
        }),
      });
      const { client } = renderWorkspace(
        "/dashboard/simulate/environments/job-done",
      );
      await waitFor(async () => expect(await saveButton()).toBeDisabled());

      // The turn took the answer mid-turn, so it is never marked completed.
      await pushJobUpdate(client, {
        ...VERSIONED,
        conversation: conversationIn("warm_idle", {
          messages: [command("completed"), asked, reply("delivered")],
        }),
      });
      await waitFor(() =>
        expect(getHarnessJob.mock.results.length).toBeGreaterThan(1),
      );

      await act(() => vi.advanceTimersByTimeAsync(SAVE_GRACE_MS));
      await waitFor(async () => expect(await saveButton()).toBeEnabled());
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Synthetic design attachment gating and continuation (P1-13)", () => {
  const makeSyntheticDesignJob = ({
    id = "job-synth-1",
    stage = "completed",
    state = stage,
    failure = null,
    extraMetadata = {},
    runtimeAvailable = true,
  } = {}) => ({
    job: {
      job_id: id,
      metadata: {
        name: "OCR Invoice Design",
        design: {
          name: "ocr_invoice_design",
          requirements: "Generate synthetic invoice OCR tasks.",
          modality: "ocr_document",
          documents: [],
          approved: stage === "generating_environment" || stage === "completed",
        },
        ...extraMetadata,
      },
      scenario_count: 10,
    },
    status: {
      state,
      stage,
      created_at: NOW,
      ...(failure ? { failure } : {}),
    },
    conversation: {
      conversation_id: `conv-${id}`,
      state: "idle",
      messages: [],
      events: [],
      runtime: { state: "cold", available: runtimeAvailable },
    },
    stage_outputs: [],
    scenarios: [JOB_SCENARIO],
  });

  beforeEach(() => {
    window.sessionStorage.clear();
    Element.prototype.scrollIntoView = vi.fn();
    resetEnvironmentsStore();
    clearScenarioSelection();
    getHarnessJob.mockReset();
    sendHarnessConversationMessage.mockReset();
    axios.get.mockReset();
    axios.post.mockReset();
    enqueueSnackbar.mockReset();
    axios.get.mockImplementation((url) => {
      const m = url.match(/\/harness-environments\/([^/]+)\/$/);
      if (m) {
        return Promise.resolve({
          data: {
            ...DETAIL_NOT_AUTHORED,
            id: m[1],
            overview: { id: m[1], name: "OCR Invoice Design" },
          },
        });
      }
      return Promise.resolve({ data: EXECUTIONS });
    });
  });

  it("does NOT offer file attach on live (completed) synthetic designs", async () => {
    getHarnessJob.mockResolvedValue(
      makeSyntheticDesignJob({ stage: "completed" }),
    );
    renderWorkspace("/dashboard/simulate/environments/job-synth-1");
    await screen.findByPlaceholderText(CONSOLE_COPY.placeholder);
    expect(screen.queryByRole("button", { name: CONSOLE_COPY.attach })).toBeNull();
  });

  it("does NOT offer file attach while a synthetic design is building", async () => {
    getHarnessJob.mockResolvedValue(
      makeSyntheticDesignJob({ stage: "generating_environment" }),
    );
    renderWorkspace("/dashboard/simulate/environments/job-synth-1");
    await screen.findByPlaceholderText(CONSOLE_COPY.placeholder);
    expect(screen.queryByRole("button", { name: CONSOLE_COPY.attach })).toBeNull();
  });

  it("does NOT offer file attach on non-continuable failed synthetic designs or source-reviewed designs", async () => {
    getHarnessJob.mockResolvedValue(
      makeSyntheticDesignJob({
        stage: "failed",
        failure: { code: "sandbox_crashed", message: "Crashed" },
        runtimeAvailable: false,
      }),
    );
    const { unmount } = renderWorkspace(
      "/dashboard/simulate/environments/job-synth-1",
    );
    await screen.findByText(/Requested environment/i);
    expect(screen.queryByRole("button", { name: CONSOLE_COPY.attach })).toBeNull();
    unmount();

    getHarnessJob.mockResolvedValue(
      makeSyntheticDesignJob({
        stage: "failed",
        failure: { code: "design_waiting", message: "Waiting for answer" },
        runtimeAvailable: false,
        extraMetadata: {
          design_source_selection: {
            document_ids: ["doc-0"],
            knowledge_base: [],
          },
          design_source_pin: {
            review_id: "rev-1",
            id: "snap-1",
            digest: "sha256:abc",
          },
        },
      }),
    );
    renderWorkspace("/dashboard/simulate/environments/job-synth-1");
    await screen.findByText(/Requested environment/i);
    expect(screen.queryByRole("button", { name: CONSOLE_COPY.attach })).toBeNull();
  });

  it("offers file attach on design_waiting / design_unfinished, continues with document_ids, and sends typed text before navigating", async () => {
    const events = [];
    const pausedJob = makeSyntheticDesignJob({
      id: "job-synth-1",
      stage: "failed",
      failure: { code: "design_waiting", message: "Waiting for your answer" },
      runtimeAvailable: false,
    });
    const continuedJob = makeSyntheticDesignJob({
      id: "job-synth-2",
      stage: "queued",
      runtimeAvailable: true,
    });
    getHarnessJob.mockImplementation((id) =>
      Promise.resolve(id === "job-synth-2" ? continuedJob : pausedJob),
    );
    axios.post.mockImplementation((url) => {
      if (url.includes("/harness-environment-designs/documents/")) {
        events.push("upload");
        return Promise.resolve({
          data: {
            id: "11111111-1111-4111-8111-111111111111",
            name: "sample.png",
            content_type: "image/png",
            sha256: "a".repeat(64),
            size: 128,
          },
        });
      }
      if (url.includes("/harness-environment-designs/job-synth-1/continue/")) {
        events.push("continue");
        return Promise.resolve({ data: continuedJob });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });
    sendHarnessConversationMessage.mockImplementation(async (id, payload) => {
      events.push(`send:${id}`);
      return { conversation_id: `conv-${id}`, messages: [payload] };
    });

    const { container } = renderWorkspace(
      "/dashboard/simulate/environments/job-synth-1",
    );

    const attachBtn = await screen.findByRole("button", {
      name: CONSOLE_COPY.attach,
    });
    expect(attachBtn).toBeEnabled();

    const fileInput = container.querySelector('input[type="file"]');
    expect(fileInput).not.toBeNull();
    const sampleFile = new File(["png-bytes"], "sample.png", {
      type: "image/png",
    });
    fireEvent.change(fileInput, { target: { files: [sampleFile] } });

    const textbox = screen.getByPlaceholderText(CONSOLE_COPY.placeholder);
    fireEvent.change(textbox, {
      target: { value: "Use this invoice layout for the next batch." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/simulate/environments/job-synth-2",
      ),
    );

    expect(events).toEqual(["upload", "continue", "send:job-synth-2"]);
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environment-designs/job-synth-1/continue/",
      {
        idempotency_key: "idem-key-1",
        document_ids: ["11111111-1111-4111-8111-111111111111"],
      },
    );
    expect(sendHarnessConversationMessage).toHaveBeenCalledWith(
      "job-synth-2",
      expect.objectContaining({
        kind: "user_message",
        content:
          "Use this invoice layout for the next batch.\nAttached samples: sample.png",
      }),
    );
  });
});
