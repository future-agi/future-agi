import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import {
  RUN_GROUP_MEMBER_CREATE_STATUS,
  resetAllPendingRunGroupSubmissions,
} from "src/api/simulate-environments/runGroups";

const navigateMock = vi.hoisted(() => vi.fn());
const enqueueSnackbarMock = vi.hoisted(() => vi.fn());
const capabilityState = vi.hoisted(() => ({ liveViewAllowed: true }));
const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPostMock = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => navigateMock,
  };
});

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => enqueueSnackbarMock(...args),
  };
});

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    FIX_MY_AGENT: "fix_my_agent",
    SIMULATE_LIVE_VIEW: "simulate.liveView",
  },
  useFeatureAllowed: (featureId) => ({
    allowed:
      featureId === "simulate.liveView"
        ? capabilityState.liveViewAllowed
        : true,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => axiosGetMock(...args),
      post: (...args) => axiosPostMock(...args),
    },
  };
});

const RunInMoreEnvironmentsDialog = (
  await import("../RunInMoreEnvironmentsDialog")
).default;
const RunSimulationMenu = (await import("../../runFromCode/RunSimulationMenu"))
  .default;

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

const AGENT_VERSION_ID_V4 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4";
const AGENT_VERSION_ID_V5 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5";
const SAME_AGENT_ENV_3 = "99999999-9999-4999-8999-999999999993";
const OTHER_AGENT_ENV = "99999999-9999-4999-8999-999999999991";
const PAGE_2_ENV = "99999999-9999-4999-8999-999999999994";

const CURRENT_ENV = {
  id: LIVE_VIEW_IDS.environmentId,
  name: "Customer Support Line",
  agentVersion: { id: AGENT_VERSION_ID_V4, version_number: 4 },
  testSubject: {
    id: "agent-support-1",
    name: "Support Agent",
    active_version: "v4",
  },
};

const VERSIONS_V4_RESPONSE = {
  agent: [
    {
      id: AGENT_VERSION_ID_V4,
      label: "v4",
      status: "active",
      is_default: true,
    },
  ],
  environment: [],
  suite: [],
  locked_versions: [],
};

const VERSIONS_V5_RESPONSE = {
  agent: [
    {
      id: AGENT_VERSION_ID_V5,
      label: "v5",
      status: "active",
      is_default: true,
    },
  ],
  environment: [],
  suite: [],
  locked_versions: [],
};

const CANDIDATE_ENVIRONMENTS = {
  count: 3,
  total_pages: 1,
  current_page: 1,
  next: null,
  previous: null,
  results: [
    {
      id: LIVE_VIEW_IDS.environmentId,
      name: "Customer Support Line",
      status: "completed",
      stage: "completed",
      agent_type: "voice",
      scenario_count: 52,
      environment_version: { version_number: 3 },
      agent: { id: "agent-support-1", name: "Support Agent" },
    },
    {
      id: LIVE_VIEW_IDS.secondEnvironmentId,
      name: "Billing Escalation Desk",
      status: "building",
      stage: "building",
      agent_type: "voice",
      scenario_count: 24,
      environment_version: { version_number: 2 },
      agent: { id: "agent-support-1", name: "Support Agent" },
    },
    {
      id: SAME_AGENT_ENV_3,
      name: "Returns & Exchanges",
      status: "completed",
      stage: "completed",
      agent_type: "voice",
      scenario_count: 31,
      environment_version: { version_number: 3 },
      agent: { id: "agent-support-1", name: "Support Agent" },
    },
    {
      id: OTHER_AGENT_ENV,
      name: "Unrelated Sales Bot",
      status: "completed",
      stage: "completed",
      agent_type: "voice",
      scenario_count: 18,
      environment_version: { version_number: 1 },
      agent: { id: "agent-other-2", name: "Other Agent" },
    },
  ],
};

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, retryDelay: 0 },
      mutations: { retry: false },
    },
  });

  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <ThemeProvider theme={testTheme}>{children}</ThemeProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };

  return render(ui, { wrapper: Wrapper });
}

describe("RunInMoreEnvironmentsDialog & RunSimulationMenu (LV-F13 / T19)", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosPostMock.mockReset();
    navigateMock.mockReset();
    enqueueSnackbarMock.mockReset();
    resetAllPendingRunGroupSubmissions();
    capabilityState.liveViewAllowed = true;
    axiosGetMock.mockImplementation((url) => {
      if (String(url).includes("/versions/")) {
        return Promise.resolve({ data: VERSIONS_V4_RESPONSE });
      }
      return Promise.resolve({ data: CANDIDATE_ENVIRONMENTS });
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    resetAllPendingRunGroupSubmissions();
  });

  it("restricts candidates to same-agent environments, shows 'Pick at least one', and keeps submit disabled until >=1 is picked", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={CURRENT_ENV}
        trials={2}
      />,
    );

    const dialog = await screen.findByRole("dialog", {
      name: "Run in more environments",
    });

    await screen.findByText("Billing Escalation Desk");

    // Server request filters strictly by current agent_definition_id.
    expect(axiosGetMock).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/",
      expect.objectContaining({
        params: expect.objectContaining({
          agent_definition_id: "agent-support-1",
          page: 1,
          limit: 20,
        }),
      }),
    );

    // Different-agent environments are excluded even if returned by the server.
    expect(within(dialog).queryByText("Unrelated Sales Bot")).toBeNull();
    expect(within(dialog).getAllByRole("checkbox")).toHaveLength(2);
    expect(
      within(dialog).getByTestId("run-group-agent-version"),
    ).toHaveTextContent("Agent v4");

    expect(
      within(dialog).getByTestId("run-group-validation"),
    ).toHaveTextContent("Pick at least one");
    expect(
      within(dialog).queryByRole("button", { name: "Run in 1" }),
    ).toBeNull();
    expect(
      within(dialog).getByRole("button", { name: "Run in environments" }),
    ).toBeDisabled();

    await user.click(within(dialog).getByText("Billing Escalation Desk"));

    expect(
      within(dialog).queryByTestId("run-group-validation"),
    ).not.toBeInTheDocument();
    expect(
      within(dialog).getByTestId("run-group-selection-summary"),
    ).toHaveTextContent("2 runs, side by side");
    expect(
      within(dialog).getByRole("button", { name: "Run in 2" }),
    ).toBeEnabled();
  });

  it("pins agent_version_id on POST /simulate/api/run-groups/ and navigates on full success", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    axiosPostMock.mockResolvedValueOnce({
      data: {
        group_id: LIVE_VIEW_IDS.groupId,
        runs: [
          {
            environment_id: LIVE_VIEW_IDS.environmentId,
            run_test_id: LIVE_VIEW_IDS.runTestId,
            test_execution_id: LIVE_VIEW_IDS.testExecutionId,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED,
            error: null,
          },
          {
            environment_id: SAME_AGENT_ENV_3,
            run_test_id: "22222222-2222-4222-8222-222222222229",
            test_execution_id: "11111111-1111-4111-8111-111111111119",
            status: RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED,
            error: null,
          },
        ],
      },
    });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={onClose}
        env={CURRENT_ENV}
        trials={3}
      />,
    );

    await screen.findByText("Returns & Exchanges");
    await user.click(screen.getByText("Returns & Exchanges"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));

    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(1));
    const [url, payload, config] = axiosPostMock.mock.calls[0];
    expect(url).toBe("/simulate/api/run-groups/");
    expect(payload).toEqual({
      environment_ids: [LIVE_VIEW_IDS.environmentId, SAME_AGENT_ENV_3],
      trials: 3,
      agent_version_id: AGENT_VERSION_ID_V4,
    });
    expect(typeof config.headers["Idempotency-Key"]).toBe("string");
    expect(config.headers["Idempotency-Key"].length).toBeGreaterThan(0);

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(navigateMock).toHaveBeenCalledWith(
      paths.dashboard.simulate.environments.execution(
        LIVE_VIEW_IDS.environmentId,
        LIVE_VIEW_IDS.runTestId,
        LIVE_VIEW_IDS.testExecutionId,
      ),
      { state: { groupId: LIVE_VIEW_IDS.groupId, memberCount: 2 } },
    );
    expect(enqueueSnackbarMock).not.toHaveBeenCalled();
  });

  it("displays partial failure clearly while navigating to the first started run (T19)", async () => {
    const user = userEvent.setup();
    axiosPostMock.mockResolvedValueOnce({
      data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={CURRENT_ENV}
        trials={2}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await user.click(screen.getByText("Billing Escalation Desk"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));

    const partialAlert = await screen.findByTestId("run-group-partial-failure");
    expect(partialAlert).toHaveTextContent("1 of 2 runs started");
    expect(partialAlert).toHaveTextContent(
      "Billing Escalation Desk didn't start: Environment build is not ready to run.",
    );

    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      expect.stringContaining("Environment build is not ready to run."),
      { variant: "warning" },
    );
    expect(navigateMock).toHaveBeenCalledWith(
      paths.dashboard.simulate.environments.execution(
        LIVE_VIEW_IDS.environmentId,
        LIVE_VIEW_IDS.runTestId,
        LIVE_VIEW_IDS.testExecutionId,
      ),
      expect.objectContaining({
        state: expect.objectContaining({
          groupId: LIVE_VIEW_IDS.groupId,
          memberCount: 2,
          partialFailures: [
            expect.objectContaining({
              environmentId: LIVE_VIEW_IDS.secondEnvironmentId,
              environmentName: "Billing Escalation Desk",
              code: "environment_not_ready",
              message: "Environment build is not ready to run.",
            }),
          ],
        }),
      }),
    );
  });

  it("shows all-members-failed error details without navigating and keeps retry available", async () => {
    const user = userEvent.setup();
    axiosPostMock
      .mockResolvedValueOnce({
        data: {
          group_id: LIVE_VIEW_IDS.groupId,
          runs: [
            {
              environment_id: LIVE_VIEW_IDS.environmentId,
              run_test_id: null,
              test_execution_id: null,
              status: RUN_GROUP_MEMBER_CREATE_STATUS.FAILED,
              error: {
                code: "insufficient_credits",
                message: "Workspace is out of simulation credits.",
              },
            },
            {
              environment_id: LIVE_VIEW_IDS.secondEnvironmentId,
              run_test_id: null,
              test_execution_id: null,
              status: RUN_GROUP_MEMBER_CREATE_STATUS.FAILED,
              error: {
                code: "environment_not_ready",
                message: "Environment build is not ready to run.",
              },
            },
          ],
        },
      })
      .mockResolvedValueOnce({
        data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
      });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={CURRENT_ENV}
        trials={2}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await user.click(screen.getByText("Billing Escalation Desk"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));

    const allFailedAlert = await screen.findByTestId("run-group-all-failed");
    expect(allFailedAlert).toHaveTextContent("No runs started");
    expect(allFailedAlert).toHaveTextContent(
      "Customer Support Line didn't start: Workspace is out of simulation credits.",
    );
    expect(allFailedAlert).toHaveTextContent(
      "Billing Escalation Desk didn't start: Environment build is not ready to run.",
    );
    expect(navigateMock).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Open started run" }),
    ).toBeNull();

    // Retry remains available and starts cleanly with a new key since the prior outcome resolved.
    const retryButton = screen.getByRole("button", { name: "Run in 2" });
    expect(retryButton).toBeEnabled();
    await user.click(retryButton);
    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(2));
    expect(axiosPostMock.mock.calls[1][2].headers["Idempotency-Key"]).not.toBe(
      axiosPostMock.mock.calls[0][2].headers["Idempotency-Key"],
    );
  });

  it("replays exact stored payload and Idempotency-Key across close/reopen even when repeats and agent defaults change, and supports explicit Discard", async () => {
    const user = userEvent.setup();
    let currentVersionsPayload = VERSIONS_V4_RESPONSE;
    axiosGetMock.mockImplementation((url) => {
      if (String(url).includes("/versions/")) {
        return Promise.resolve({ data: currentVersionsPayload });
      }
      return Promise.resolve({ data: CANDIDATE_ENVIRONMENTS });
    });

    axiosPostMock
      .mockRejectedValueOnce({ detail: "Gateway timeout — response lost." })
      .mockResolvedValueOnce({
        data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
      })
      .mockRejectedValueOnce({ detail: "Second lost response." })
      .mockResolvedValueOnce({
        data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
      });

    const versionedEnvV4 = {
      ...CURRENT_ENV,
      versioning: { enabled: true },
    };

    const firstRender = renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={versionedEnvV4}
        trials={2}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await screen.findByText("Agent v4");
    await user.click(screen.getByText("Billing Escalation Desk"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));

    expect(
      await screen.findByTestId("run-group-submit-error"),
    ).toHaveTextContent("Gateway timeout — response lost.");
    const firstPayload = axiosPostMock.mock.calls[0][1];
    const firstIdempotencyKey =
      axiosPostMock.mock.calls[0][2].headers["Idempotency-Key"];
    expect(firstPayload).toEqual({
      environment_ids: [
        LIVE_VIEW_IDS.environmentId,
        LIVE_VIEW_IDS.secondEnvironmentId,
      ],
      trials: 2,
      agent_version_id: AGENT_VERSION_ID_V4,
    });

    // Close picker; workspace repeats change from 2 -> 5 and default agent moves from v4 -> v5.
    firstRender.unmount();
    currentVersionsPayload = VERSIONS_V5_RESPONSE;
    const versionedEnvV5 = {
      ...CURRENT_ENV,
      versioning: { enabled: true },
      agentVersion: { id: AGENT_VERSION_ID_V5, version_number: 5 },
      testSubject: {
        ...CURRENT_ENV.testSubject,
        active_version: "v5",
      },
    };

    const secondRender = renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={versionedEnvV5}
        trials={5}
      />,
    );

    // Displays stored settings (Agent v4, 2 repeats) rather than mutated defaults, and locks selection.
    expect(
      await screen.findByTestId("run-group-pending-notice"),
    ).toHaveTextContent("Previous submission wasn't confirmed");
    expect(screen.getByTestId("run-group-agent-version")).toHaveTextContent(
      "Agent v4",
    );
    expect(screen.getByTestId("run-group-trials-summary")).toHaveTextContent(
      "2 repeats per scenario",
    );
    expect(
      await screen.findByRole("checkbox", { name: "Billing Escalation Desk" }),
    ).toBeDisabled();

    // Retrying replays the EXACT stored payload and Idempotency-Key.
    await user.click(screen.getByRole("button", { name: "Run in 2" }));
    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(2));
    expect(axiosPostMock.mock.calls[1][1]).toEqual(firstPayload);
    expect(axiosPostMock.mock.calls[1][2].headers["Idempotency-Key"]).toBe(
      firstIdempotencyKey,
    );
    secondRender.unmount();

    // Verify explicit Discard abandons a pending submission and applies the new defaults.
    currentVersionsPayload = VERSIONS_V4_RESPONSE;
    const thirdRender = renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={versionedEnvV4}
        trials={2}
      />,
    );
    await screen.findByText("Billing Escalation Desk");
    await waitFor(() =>
      expect(screen.getByTestId("run-group-agent-version")).toHaveTextContent(
        "Agent v4",
      ),
    );
    await user.click(screen.getByText("Billing Escalation Desk"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));
    await screen.findByTestId("run-group-submit-error");
    const discardedKey =
      axiosPostMock.mock.calls[2][2].headers["Idempotency-Key"];
    thirdRender.unmount();

    currentVersionsPayload = VERSIONS_V5_RESPONSE;
    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={versionedEnvV5}
        trials={5}
      />,
    );
    await screen.findByTestId("run-group-pending-notice");
    await user.click(screen.getByTestId("run-group-discard-pending"));

    expect(screen.queryByTestId("run-group-pending-notice")).toBeNull();
    await waitFor(() =>
      expect(screen.getByTestId("run-group-agent-version")).toHaveTextContent(
        "Agent v5",
      ),
    );
    expect(screen.getByTestId("run-group-trials-summary")).toHaveTextContent(
      "5 repeats per scenario",
    );
    await user.click(screen.getByRole("button", { name: "Run in 2" }));
    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(4));
    expect(axiosPostMock.mock.calls[3][1]).toEqual({
      environment_ids: [
        LIVE_VIEW_IDS.environmentId,
        LIVE_VIEW_IDS.secondEnvironmentId,
      ],
      trials: 5,
      agent_version_id: AGENT_VERSION_ID_V5,
    });
    expect(axiosPostMock.mock.calls[3][2].headers["Idempotency-Key"]).not.toBe(
      discardedKey,
    );
  });

  it("blocks submit until shared agent_version_id resolves when overview.agent_version is null (delayed version loading)", async () => {
    const user = userEvent.setup();
    let resolveVersions;
    const versionsPromise = new Promise((resolve) => {
      resolveVersions = resolve;
    });

    axiosGetMock.mockImplementation((url) => {
      if (String(url).includes("/versions/")) {
        return versionsPromise;
      }
      return Promise.resolve({ data: CANDIDATE_ENVIRONMENTS });
    });
    axiosPostMock.mockResolvedValueOnce({
      data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    });

    const nullableVersionEnv = {
      ...CURRENT_ENV,
      agentVersion: null,
      versioning: { enabled: true },
      testSubject: {
        id: "agent-support-1",
        name: "Support Agent",
      },
    };

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={nullableVersionEnv}
        trials={2}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await user.click(screen.getByText("Billing Escalation Desk"));

    expect(
      screen.getByTestId("run-group-agent-version-loading"),
    ).toHaveTextContent("Resolving agent version…");
    expect(screen.getByRole("button", { name: "Run in 2" })).toBeDisabled();

    // Resolve the delayed versions read; submit enables and always pins agent_version_id.
    resolveVersions({ data: VERSIONS_V4_RESPONSE });

    await waitFor(() =>
      expect(screen.getByTestId("run-group-agent-version")).toHaveTextContent(
        "Agent v4",
      ),
    );
    const submitButton = screen.getByRole("button", { name: "Run in 2" });
    expect(submitButton).toBeEnabled();

    await user.click(submitButton);
    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(1));
    expect(axiosPostMock.mock.calls[0][1].agent_version_id).toBe(
      AGENT_VERSION_ID_V4,
    );
  });

  it("shows recoverable Retry error on version-query failure and blocks submit when no shared agent version exists", async () => {
    const user = userEvent.setup();
    let versionCalls = 0;
    axiosGetMock.mockImplementation((url) => {
      if (String(url).includes("/versions/")) {
        versionCalls += 1;
        if (versionCalls <= 3) {
          return Promise.reject({
            statusCode: 500,
            detail: "Versions unavailable",
          });
        }
        return Promise.resolve({ data: VERSIONS_V4_RESPONSE });
      }
      return Promise.resolve({ data: CANDIDATE_ENVIRONMENTS });
    });

    const nullableVersionEnv = {
      ...CURRENT_ENV,
      agentVersion: null,
      versioning: { enabled: true },
      testSubject: {
        id: "agent-support-1",
        name: "Support Agent",
      },
    };

    const { unmount } = renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={nullableVersionEnv}
        trials={2}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await user.click(screen.getByText("Billing Escalation Desk"));

    const versionError = await screen.findByTestId(
      "run-group-agent-version-error",
    );
    expect(versionError).toHaveTextContent(
      "Couldn't load the shared agent version",
    );
    expect(screen.getByRole("button", { name: "Run in 2" })).toBeDisabled();

    // Clicking Retry recovers and enables submission.
    await user.click(
      within(versionError).getByRole("button", { name: "Retry" }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("run-group-agent-version-error")).toBeNull(),
    );
    expect(screen.getByTestId("run-group-agent-version")).toHaveTextContent(
      "Agent v4",
    );
    expect(screen.getByRole("button", { name: "Run in 2" })).toBeEnabled();
    unmount();

    // Nullable overview.agent_version with versioning explicitly disabled also blocks submit.
    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={{
          ...CURRENT_ENV,
          agentVersion: null,
          versioning: { enabled: false },
          testSubject: { id: "agent-support-1", name: "Support Agent" },
        }}
        trials={2}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await user.click(screen.getByText("Billing Escalation Desk"));
    expect(
      screen.getByTestId("run-group-agent-version-error"),
    ).toHaveTextContent("doesn't have a pinned agent version");
    expect(screen.getByRole("button", { name: "Run in 2" })).toBeDisabled();
  });

  it("uses server-side pagination and preserves selections across pages", async () => {
    const user = userEvent.setup();
    axiosGetMock.mockImplementation((url, { params } = {}) => {
      if (params?.page === 2) {
        return Promise.resolve({
          data: {
            count: 22,
            total_pages: 2,
            current_page: 2,
            next: null,
            previous: "page=1",
            results: [
              {
                id: PAGE_2_ENV,
                name: "West Coast Billing",
                status: "completed",
                stage: "completed",
                agent_type: "voice",
                scenario_count: 14,
                environment_version: { version_number: 5 },
                agent: { id: "agent-support-1", name: "Support Agent" },
              },
            ],
          },
        });
      }
      return Promise.resolve({
        data: {
          ...CANDIDATE_ENVIRONMENTS,
          count: 22,
          total_pages: 2,
          current_page: 1,
          next: "page=2",
        },
      });
    });

    axiosPostMock.mockResolvedValueOnce({
      data: {
        group_id: LIVE_VIEW_IDS.groupId,
        runs: [
          {
            environment_id: LIVE_VIEW_IDS.environmentId,
            run_test_id: LIVE_VIEW_IDS.runTestId,
            test_execution_id: LIVE_VIEW_IDS.testExecutionId,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED,
            error: null,
          },
          {
            environment_id: SAME_AGENT_ENV_3,
            run_test_id: "22222222-2222-4222-8222-222222222229",
            test_execution_id: "11111111-1111-4111-8111-111111111119",
            status: RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED,
            error: null,
          },
          {
            environment_id: PAGE_2_ENV,
            run_test_id: null,
            test_execution_id: null,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.FAILED,
            error: {
              code: "environment_not_ready",
              message: "West Coast build is queued.",
            },
          },
        ],
      },
    });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={CURRENT_ENV}
        trials={2}
      />,
    );

    // Select an environment on page 1.
    await screen.findByText("Returns & Exchanges");
    await user.click(screen.getByText("Returns & Exchanges"));
    expect(screen.getByRole("button", { name: "Run in 2" })).toBeEnabled();

    // Advance to page 2 and select an environment outside page 1.
    const pagination = screen.getByTestId("run-group-pagination");
    expect(pagination).toHaveTextContent("Page 1 of 2");
    await user.click(within(pagination).getByRole("button", { name: "Next" }));

    await screen.findByText("West Coast Billing");
    await user.click(screen.getByText("West Coast Billing"));
    expect(screen.getByRole("button", { name: "Run in 3" })).toBeEnabled();

    // Return to page 1 — both selections stay preserved across pages.
    await user.click(
      within(screen.getByTestId("run-group-pagination")).getByRole("button", {
        name: "Previous",
      }),
    );
    await screen.findByText("Returns & Exchanges");
    expect(screen.getByRole("button", { name: "Run in 3" })).toBeEnabled();

    // Submit and confirm page-2 environment name is preserved in partial-failure output.
    await user.click(screen.getByRole("button", { name: "Run in 3" }));
    const partialAlert = await screen.findByTestId("run-group-partial-failure");
    expect(partialAlert).toHaveTextContent(
      "West Coast Billing didn't start: West Coast build is queued.",
    );
    expect(axiosPostMock.mock.calls[0][1].environment_ids).toEqual([
      LIVE_VIEW_IDS.environmentId,
      SAME_AGENT_ENV_3,
      PAGE_2_ENV,
    ]);
  });

  it("exercises debounced server-side search with fake timers and displays filtered results", async () => {
    vi.useFakeTimers();

    axiosGetMock.mockImplementation((_url, { params } = {}) => {
      if (params?.search === "West Coast") {
        return Promise.resolve({
          data: {
            count: 1,
            total_pages: 1,
            current_page: 1,
            next: null,
            previous: null,
            results: [
              {
                id: PAGE_2_ENV,
                name: "West Coast Billing",
                status: "completed",
                stage: "completed",
                agent_type: "voice",
                scenario_count: 14,
                environment_version: { version_number: 5 },
                agent: { id: "agent-support-1", name: "Support Agent" },
              },
            ],
          },
        });
      }
      return Promise.resolve({ data: CANDIDATE_ENVIRONMENTS });
    });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={CURRENT_ENV}
        trials={2}
      />,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(screen.getByText("Returns & Exchanges")).toBeVisible();
    expect(screen.queryByText("West Coast Billing")).toBeNull();

    const searchInput = screen.getByPlaceholderText("Filter environments…");
    fireEvent.change(searchInput, { target: { value: "West Coast" } });

    // Before the 200ms debounce expires, no search query is issued.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(
      axiosGetMock.mock.calls.some(
        ([, config]) => config?.params?.search === "West Coast",
      ),
    ).toBe(false);

    // After the debounce expires, server-side search runs with the trimmed query.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(axiosGetMock).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/",
      expect.objectContaining({
        params: expect.objectContaining({
          search: "West Coast",
          page: 1,
          limit: 20,
          agent_definition_id: "agent-support-1",
        }),
      }),
    );
    expect(screen.getByText("West Coast Billing")).toBeVisible();
    expect(screen.queryByText("Returns & Exchanges")).toBeNull();
  });

  it("shows contextual same-agent count in RunSimulationMenu and opens an anchored popover when flag is on (hidden when flag is off)", async () => {
    const user = userEvent.setup();
    capabilityState.liveViewAllowed = false;

    const { unmount } = renderWithProviders(
      <RunSimulationMenu
        env={CURRENT_ENV}
        canRun
        backed
        trials={2}
        onRunHere={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Run simulation" }));
    expect(
      screen.queryByRole("menuitem", { name: /Run in more environments/ }),
    ).toBeNull();
    expect(screen.getByRole("menuitem", { name: /Run here/ })).toBeVisible();
    unmount();

    capabilityState.liveViewAllowed = true;
    renderWithProviders(
      <RunSimulationMenu
        env={CURRENT_ENV}
        canRun
        backed
        trials={2}
        onRunHere={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Run simulation" }));
    const moreItem = screen.getByRole("menuitem", {
      name: /Run in more environments/,
    });
    expect(
      await within(moreItem).findByText(
        "2 other environments test this agent — a change can fix one and break another.",
      ),
    ).toBeVisible();

    await user.click(moreItem);
    const popoverDialog = await screen.findByRole("dialog", {
      name: "Run in more environments",
    });
    expect(popoverDialog).toBeVisible();
    expect(
      within(popoverDialog).getByTestId("run-group-validation"),
    ).toHaveTextContent("Pick at least one");
    expect(
      within(popoverDialog).queryByRole("button", { name: "Run in 1" }),
    ).toBeNull();
    expect(
      within(popoverDialog).getByRole("button", {
        name: "Run in environments",
      }),
    ).toBeDisabled();
    const popoverPaper = popoverDialog.closest(".MuiPopover-paper");
    expect(popoverPaper).not.toBeNull();
    expect(window.getComputedStyle(popoverPaper).backgroundImage).toBe("none");
  });
});
