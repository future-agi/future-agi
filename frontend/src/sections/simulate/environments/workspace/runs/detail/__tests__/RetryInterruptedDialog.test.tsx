import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";

import { palette } from "src/theme/palette";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { liveRunKey } from "src/api/simulate-environments/liveRun";

const axiosGet = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args: unknown[]) => axiosGet(...args),
      post: (...args: unknown[]) => axiosPost(...args),
    },
  };
});

const { endpoints } = await import("src/utils/axios");
const { default: RetryInterruptedDialog } = await import(
  "../RetryInterruptedDialog"
);

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function renderDialog(
  props: Partial<Parameters<typeof RetryInterruptedDialog>[0]> = {},
) {
  const onClose = props.onClose ?? vi.fn();
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  const view = render(
    <ThemeProvider theme={appTheme}>
      <QueryClientProvider client={client}>
        <SnackbarProvider>
          <RetryInterruptedDialog
            open
            executionId={LIVE_VIEW_IDS.testExecutionId}
            unfinishedCount={2}
            onClose={onClose}
            {...props}
          />
        </SnackbarProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { ...view, onClose, client };
}

beforeEach(() => {
  axiosGet.mockReset();
  axiosPost.mockReset();
});

describe("RetryInterruptedDialog (T21)", () => {
  it("does not fetch resume-plan while closed", () => {
    renderDialog({ open: false });

    expect(axiosGet).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("fetches resume-plan on open and renders unfinished trials, finished copy, and external-action warning", async () => {
    let resolvePlan!: (value: {
      data: typeof LIVE_VIEW_FIXTURES.resumePlan;
    }) => void;
    axiosGet.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePlan = resolve;
        }),
    );

    renderDialog();

    expect(axiosGet).toHaveBeenCalledWith(
      `/simulate/v3/test-executions/${LIVE_VIEW_IDS.testExecutionId}/resume-plan/`,
      { signal: expect.any(AbortSignal) },
    );
    expect(
      screen.getByText("Checking which trials will restart…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry 2" })).toBeDisabled();

    resolvePlan({ data: LIVE_VIEW_FIXTURES.resumePlan });

    expect(
      await screen.findByText(
        "These restart from their seed. The 2 that finished aren't charged again.",
      ),
    ).toBeInTheDocument();

    const list = screen.getByTestId("retry-unfinished-list");
    const items = within(list).getAllByRole("listitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "Cancel annual subscription · Trial 1",
      "Update shipping address · Trial 1",
    ]);

    const warning = screen.getByTestId("retry-external-action-warning");
    expect(warning).toHaveTextContent("Live-system tools may act again");
    expect(warning).toHaveTextContent("send_refund_email");
    expect(screen.getByRole("button", { name: "Retry 2" })).toBeEnabled();
  });

  it("omits external-action warning when external_action_tools is empty and handles zero finished trials", async () => {
    axiosGet.mockResolvedValueOnce({
      data: {
        unfinished: [
          {
            scenario_key: "refund__t2",
            scenario_name: "Eligible refund request",
            trial_index: 2,
          },
        ],
        finished_count: 0,
        external_action_tools: [],
      },
    });

    renderDialog({ unfinishedCount: 1 });

    expect(
      await screen.findByText("This restarts from its seed."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/that finished aren't charged again/),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Eligible refund request · Trial 2"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("retry-external-action-warning"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry 1" })).toBeEnabled();
  });

  it("disables confirmation when resume-plan returns no unfinished trials", async () => {
    axiosGet.mockResolvedValueOnce({
      data: {
        unfinished: [],
        finished_count: 10,
        external_action_tools: [],
      },
    });

    renderDialog({ unfinishedCount: 2 });

    expect(
      await screen.findByText("There are no unfinished trials left to retry."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry 0" })).toBeDisabled();
  });

  it("fails closed on resume-plan error and retries fetching on Try again", async () => {
    const user = userEvent.setup();
    axiosGet
      .mockRejectedValueOnce({
        message: "Resume plan temporarily unavailable.",
        statusCode: 503,
      })
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.resumePlan });

    renderDialog();

    expect(
      await screen.findByText("Couldn't load the retry plan"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Resume plan temporarily unavailable."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry 2" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(
      await screen.findByText("Cancel annual subscription · Trial 1"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry 2" })).toBeEnabled();
  });

  it("submits rerun-calls with unfinished_only: true on confirm and closes once settled", async () => {
    const user = userEvent.setup();
    axiosGet.mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.resumePlan });
    axiosPost.mockResolvedValueOnce({ data: { success_count: 2 } });

    const { onClose } = renderDialog();

    const confirmButton = await screen.findByRole("button", {
      name: "Retry 2",
    });
    await waitFor(() => expect(confirmButton).toBeEnabled());
    await user.click(confirmButton);

    await waitFor(() =>
      expect(axiosPost).toHaveBeenCalledWith(
        endpoints.testExecutions.rerunExecution(LIVE_VIEW_IDS.testExecutionId),
        {
          rerun_type: "call_and_eval",
          unfinished_only: true,
        },
      ),
    );
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });

  it("keeps the dialog open when rerun-calls fails", async () => {
    const user = userEvent.setup();
    axiosGet.mockResolvedValue({ data: LIVE_VIEW_FIXTURES.resumePlan });
    axiosPost.mockRejectedValueOnce({
      error: "rerun_in_progress",
      message: "Run is already active.",
      statusCode: 409,
    });

    const { onClose } = renderDialog();

    const confirmButton = await screen.findByRole("button", {
      name: "Retry 2",
    });
    await waitFor(() => expect(confirmButton).toBeEnabled());
    await user.click(confirmButton);

    expect(
      await screen.findByText("Run is already active."),
    ).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Retry 2" })).toBeEnabled(),
    );
  });

  it("uses singular grammar when exactly 1 trial finished", async () => {
    axiosGet.mockResolvedValueOnce({
      data: {
        unfinished: LIVE_VIEW_FIXTURES.resumePlan.unfinished,
        finished_count: 1,
        external_action_tools: [],
      },
    });

    renderDialog();

    expect(
      await screen.findByText(
        "These restart from their seed. The 1 that finished isn't charged again.",
      ),
    ).toBeInTheDocument();
  });

  it("renders accurate titles for mixed, interrupted-only, not-started-only, and unknown breakdowns", async () => {
    // 1. Mixed unfinished trials derived from live snapshot cache
    axiosGet.mockResolvedValueOnce({
      data: {
        unfinished: [
          {
            scenario_key: "cancel-subscription__t1",
            scenario_name: "Cancel annual subscription",
            trial_index: 1,
          },
          {
            scenario_key: "address-change__t1",
            scenario_name: "Update shipping address",
            trial_index: 1,
          },
          {
            scenario_key: "loyalty-credit__t1",
            scenario_name: "Apply loyalty credit",
            trial_index: 1,
          },
        ],
        finished_count: 1,
        external_action_tools: [],
      },
    });

    const mixedClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    mixedClient.setQueryData(liveRunKey(LIVE_VIEW_IDS.testExecutionId), {
      ...LIVE_VIEW_FIXTURES.snapshotStopped,
      run: {
        ...LIVE_VIEW_FIXTURES.snapshotStopped.run,
        counts: {
          ...LIVE_VIEW_FIXTURES.snapshotStopped.run.counts,
          interrupted: 1,
          not_started: 2,
        },
      },
      trials: [
        {
          ...LIVE_VIEW_FIXTURES.snapshotStopped.trials[2],
          scenario_key: "cancel-subscription__t1",
          state: "interrupted",
        },
        {
          ...LIVE_VIEW_FIXTURES.snapshotStopped.trials[3],
          scenario_key: "address-change__t1",
          state: "not_started",
        },
        {
          ...LIVE_VIEW_FIXTURES.snapshotStopped.trials[3],
          call_execution_id: "call-extra-not-started",
          scenario_key: "loyalty-credit__t1",
          scenario_name: "Apply loyalty credit",
          state: "not_started",
        },
      ],
    });

    const { unmount: unmountMixed } = render(
      <ThemeProvider theme={appTheme}>
        <QueryClientProvider client={mixedClient}>
          <SnackbarProvider>
            <RetryInterruptedDialog
              open
              executionId={LIVE_VIEW_IDS.testExecutionId}
              unfinishedCount={3}
              onClose={vi.fn()}
            />
          </SnackbarProvider>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(
      await screen.findByText(
        "Retry 3 unfinished (1 interrupted, 2 not started)?",
      ),
    ).toBeInTheDocument();
    unmountMixed();

    // 2. Only interrupted
    axiosGet.mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.resumePlan });
    const { unmount: unmountInterrupted } = renderDialog({
      unfinishedCount: 2,
      interruptedCount: 2,
      notStartedCount: 0,
    });
    expect(
      await screen.findByText("Retry 2 interrupted?"),
    ).toBeInTheDocument();
    unmountInterrupted();

    // 3. Only not started
    axiosGet.mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.resumePlan });
    const { unmount: unmountNotStarted } = renderDialog({
      unfinishedCount: 2,
      interruptedCount: 0,
      notStartedCount: 2,
    });
    expect(
      await screen.findByText("Retry 2 not started?"),
    ).toBeInTheDocument();
    unmountNotStarted();

    // 4. Breakdown unavailable fallback (known count)
    axiosGet.mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.resumePlan });
    const { unmount: unmountFallbackCount } = renderDialog({
      unfinishedCount: 2,
    });
    expect(
      await screen.findByText("Retry 2 unfinished?"),
    ).toBeInTheDocument();
    unmountFallbackCount();

    // 5. Breakdown and count both unavailable while loading
    axiosGet.mockImplementationOnce(() => new Promise(() => {}));
    renderDialog({ unfinishedCount: null });
    expect(screen.getByText("Retry unfinished trials?")).toBeInTheDocument();
  });

  it("uses singular body copy when exactly 1 trial is unfinished", async () => {
    const singlePlan = {
      unfinished: [LIVE_VIEW_FIXTURES.resumePlan.unfinished[0]],
      finished_count: 1,
      external_action_tools: ["send_refund_email"],
    };
    axiosGet.mockResolvedValueOnce({ data: singlePlan });

    const { unmount } = renderDialog({ unfinishedCount: 1 });
    expect(
      await screen.findByText(
        "This restarts from its seed. The 1 that finished isn't charged again.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Retrying restarts this trial from its seed. These live-system tools could act again:",
      ),
    ).toBeInTheDocument();
    unmount();

    axiosGet.mockResolvedValueOnce({
      data: {
        unfinished: [LIVE_VIEW_FIXTURES.resumePlan.unfinished[0]],
        finished_count: 0,
        external_action_tools: [],
      },
    });
    renderDialog({ unfinishedCount: 1 });
    expect(
      await screen.findByText("This restarts from its seed."),
    ).toBeInTheDocument();
  });
});
