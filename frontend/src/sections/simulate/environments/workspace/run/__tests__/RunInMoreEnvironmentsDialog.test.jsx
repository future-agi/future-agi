import { beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { RUN_GROUP_MEMBER_CREATE_STATUS } from "src/api/simulate-environments/runGroups";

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

const CURRENT_ENV = {
  id: LIVE_VIEW_IDS.environmentId,
  name: "Customer Support Line",
  testSubject: { id: "agent-support-1", name: "Support Agent" },
};

const CANDIDATE_ENVIRONMENTS = {
  count: 3,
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
      id: "99999999-9999-4999-8999-999999999991",
      name: "After-Hours Triage",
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
      queries: { retry: false },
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
    vi.clearAllMocks();
    capabilityState.liveViewAllowed = true;
    axiosGetMock.mockResolvedValue({ data: CANDIDATE_ENVIRONMENTS });
  });

  it("shows 'Pick at least one' validation and keeps submit disabled until >=1 environment is picked", async () => {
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
    expect(
      within(dialog).getByTestId("run-group-validation"),
    ).toHaveTextContent("Pick at least one");
    const submitButton = within(dialog).getByRole("button", {
      name: "Run in 1",
    });
    expect(submitButton).toBeDisabled();

    // Same-agent environment is sorted first and marked.
    const checkboxes = within(dialog).getAllByRole("checkbox");
    expect(checkboxes).toHaveLength(2);
    expect(checkboxes[0]).toHaveAttribute(
      "aria-label",
      "Billing Escalation Desk",
    );
    expect(within(dialog).getByText(/Same agent/)).toBeVisible();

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

  it("submits idempotent POST /simulate/api/run-groups/ and navigates on full success", async () => {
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
            environment_id: "99999999-9999-4999-8999-999999999991",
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

    await screen.findByText("After-Hours Triage");
    await user.click(screen.getByText("After-Hours Triage"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));

    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(1));
    const [url, payload, config] = axiosPostMock.mock.calls[0];
    expect(url).toBe("/simulate/api/run-groups/");
    expect(payload).toEqual({
      environment_ids: [
        LIVE_VIEW_IDS.environmentId,
        "99999999-9999-4999-8999-999999999991",
      ],
      trials: 3,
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
      { state: { groupId: LIVE_VIEW_IDS.groupId } },
    );
    expect(enqueueSnackbarMock).not.toHaveBeenCalled();
  });

  it("displays partial failure clearly while navigating to the first started run (T19)", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    axiosPostMock.mockResolvedValueOnce({
      data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={onClose}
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

  it("keeps dialog open and does not navigate when every member fails to start", async () => {
    const user = userEvent.setup();
    axiosPostMock.mockResolvedValueOnce({
      data: {
        group_id: LIVE_VIEW_IDS.groupId,
        runs: [
          {
            environment_id: LIVE_VIEW_IDS.environmentId,
            run_test_id: null,
            test_execution_id: null,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.FAILED,
            error: {
              code: "environment_not_ready",
              message: "Primary environment is not ready.",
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
    });

    renderWithProviders(
      <RunInMoreEnvironmentsDialog
        open
        onClose={vi.fn()}
        env={CURRENT_ENV}
        trials={1}
      />,
    );

    await screen.findByText("Billing Escalation Desk");
    await user.click(screen.getByText("Billing Escalation Desk"));
    await user.click(screen.getByRole("button", { name: "Run in 2" }));

    const allFailedAlert = await screen.findByTestId("run-group-all-failed");
    expect(allFailedAlert).toHaveTextContent("No runs started");
    expect(allFailedAlert).toHaveTextContent(
      "Primary environment is not ready.",
    );
    expect(allFailedAlert).toHaveTextContent(
      "Environment build is not ready to run.",
    );
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("reuses the same Idempotency-Key when retrying the same selection after a request failure", async () => {
    const user = userEvent.setup();
    axiosPostMock
      .mockRejectedValueOnce({ detail: "Temporary service interruption." })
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
    expect(
      await screen.findByTestId("run-group-submit-error"),
    ).toHaveTextContent("Temporary service interruption.");

    await user.click(screen.getByRole("button", { name: "Run in 2" }));
    await waitFor(() => expect(axiosPostMock).toHaveBeenCalledTimes(2));

    expect(axiosPostMock.mock.calls[0][2].headers["Idempotency-Key"]).toBe(
      axiosPostMock.mock.calls[1][2].headers["Idempotency-Key"],
    );
  });

  it("wires 'Run in more environments' in RunSimulationMenu only when simulate.liveView is allowed", async () => {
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
    await user.click(
      screen.getByRole("menuitem", { name: /Run in more environments/ }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Run in more environments" }),
    ).toBeVisible();
  });
});
