import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { palette } from "src/theme/palette";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";

const reliabilityHook = vi.hoisted(() => ({
  data: undefined as unknown,
}));

const liveViewFeature = vi.hoisted(() => ({
  allowed: false,
}));

const matchingCalls = vi.hoisted(() => vi.fn());
const axiosGet = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("src/hooks/useCapabilities")>();
  return {
    ...actual,
    useFeatureAllowed: (featureId: string) => ({
      allowed:
        featureId === actual.CAPABILITY.SIMULATE_LIVE_VIEW
          ? liveViewFeature.allowed
          : false,
      reasonCode: null,
      isLoading: false,
      isError: false,
    }),
  };
});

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

vi.mock("src/api/simulate-environments/runAnalytics", () => ({
  useRunReliability: () => ({ data: reliabilityHook.data }),
}));

vi.mock("src/api/simulate-environments/rerunScenarios", async (orig) => {
  const actual =
    await orig<typeof import("src/api/simulate-environments/rerunScenarios")>();
  return {
    ...actual,
    listMatchingCalls: (...args: unknown[]) => matchingCalls(...args),
  };
});

const { endpoints } = await import("src/utils/axios");
const { default: RunAgainMenu } = await import("../RunAgainMenu");

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function renderMenu(props: Partial<Parameters<typeof RunAgainMenu>[0]> = {}) {
  const onStartRun = props.onStartRun ?? vi.fn();
  const onStartRunWithCurrentVersions =
    props.onStartRunWithCurrentVersions ?? vi.fn();
  const onReevaluate = props.onReevaluate ?? vi.fn();
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  render(
    <ThemeProvider theme={appTheme}>
      <QueryClientProvider client={client}>
        <SnackbarProvider>
          <RunAgainMenu
            executionId={LIVE_VIEW_IDS.testExecutionId}
            canRun
            trials={3}
            scenarioIds={["s1", "s2", "s3"]}
            onStartRun={onStartRun}
            onStartRunWithCurrentVersions={onStartRunWithCurrentVersions}
            onReevaluate={onReevaluate}
            {...props}
          />
        </SnackbarProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { onStartRun, onStartRunWithCurrentVersions, onReevaluate };
}

beforeEach(() => {
  liveViewFeature.allowed = false;
  reliabilityHook.data = {
    flaky: 1,
    rows: [
      { scenario_key: "s1", verdict: "failed" },
      { scenario_key: "s2", verdict: "flaky" },
      { scenario_key: "s3", verdict: "passed" },
    ],
  };
  matchingCalls.mockReset();
  axiosGet.mockReset();
  axiosPost.mockReset();
});

describe("RunAgainMenu (flag off)", () => {
  it("lists Re-run failed, Re-run flaky, and Re-run all with counts and invokes onStartRun", async () => {
    const user = userEvent.setup();
    const { onStartRun } = renderMenu({
      resume: { resumable: true, finished: 10, unfinished: 2, history: [] },
    });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    const items = screen.getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      expect.stringContaining("Re-run failed (1)"),
      expect.stringContaining("Re-run flaky (1)"),
      expect.stringContaining("Re-run all"),
    ]);
    expect(screen.queryByText("Unfinished work")).not.toBeInTheDocument();
    expect(screen.queryByText(/Retry .* interrupted/)).not.toBeInTheDocument();

    await user.click(screen.getByRole("menuitem", { name: /Re-run failed/ }));
    expect(onStartRun).toHaveBeenCalledWith(["s1"], 3);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(screen.getByRole("menuitem", { name: /Re-run flaky/ }));
    expect(onStartRun).toHaveBeenCalledWith(["s2"], 3);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(screen.getByRole("menuitem", { name: /Re-run all/ }));
    expect(onStartRun).toHaveBeenCalledWith(["s1", "s2", "s3"], 3);
  });

  it("disables Re-run failed and Re-run flaky with plain reasons when counts are 0", async () => {
    const user = userEvent.setup();
    reliabilityHook.data = {
      flaky: 0,
      rows: [{ scenario_key: "s3", verdict: "passed" }],
    };
    renderMenu({ trials: 1 });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    const failed = screen.getByRole("menuitem", { name: /Re-run failed/ });
    const flaky = screen.getByRole("menuitem", { name: /Re-run flaky/ });
    expect(failed).toHaveAttribute("aria-disabled", "true");
    expect(failed).toHaveTextContent("No failed scenarios in this run");
    expect(flaky).toHaveAttribute("aria-disabled", "true");
    expect(flaky).toHaveTextContent(
      "Needs repeat trials to detect flaky scenarios",
    );
  });
});

describe("RunAgainMenu (simulate.liveView enabled, T21)", () => {
  beforeEach(() => {
    liveViewFeature.allowed = true;
  });

  it("shows supported items and Unfinished work -> Retry N interrupted while hiding unsupported items", async () => {
    const user = userEvent.setup();
    const { onStartRun, onStartRunWithCurrentVersions, onReevaluate } =
      renderMenu({
        resume: { resumable: true, finished: 2, unfinished: 2, history: [] },
      });

    await user.click(screen.getByRole("button", { name: "Run again" }));

    expect(screen.getByText("Unfinished work")).toBeInTheDocument();
    const items = screen.getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      expect.stringContaining("Re-run failed (1)"),
      expect.stringContaining("Re-run flaky (1)"),
      expect.stringContaining("Re-evaluate"),
      expect.stringContaining("Run all again · same versions"),
      expect.stringContaining("Run all with current versions"),
      expect.stringContaining("Retry 2 interrupted"),
    ]);

    expect(
      screen.queryByText(/Replay with recorded tools/i),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/View saved evidence/i)).not.toBeInTheDocument();

    await user.click(screen.getByRole("menuitem", { name: /Re-evaluate/ }));
    expect(onReevaluate).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Run all again · same versions/ }),
    );
    expect(onStartRun).toHaveBeenCalledWith(["s1", "s2", "s3"], 3);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Run all with current versions/ }),
    );
    expect(onStartRunWithCurrentVersions).toHaveBeenCalledWith(
      ["s1", "s2", "s3"],
      3,
    );
  });

  it("omits Unfinished work when there are no unfinished trials or run is not resumable", async () => {
    const user = userEvent.setup();
    renderMenu({
      resume: { resumable: false, finished: 3, unfinished: 0, history: [] },
    });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    expect(screen.queryByText("Unfinished work")).not.toBeInTheDocument();
    expect(screen.queryByText(/Retry .* interrupted/)).not.toBeInTheDocument();
  });

  it("opens the Retry confirmation dialog from Retry N interrupted and submits unfinished_only: true", async () => {
    const user = userEvent.setup();
    axiosGet.mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.resumePlan });
    axiosPost.mockResolvedValueOnce({ data: { success_count: 2 } });

    renderMenu({
      resume: { resumable: true, finished: 2, unfinished: 2, history: [] },
    });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Retry 2 interrupted/ }),
    );

    expect(
      await screen.findByText(
        "These restart from their seed. The 2 that finished aren't charged again.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Cancel annual subscription · Trial 1"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Update shipping address · Trial 1"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("retry-external-action-warning"),
    ).toHaveTextContent("send_refund_email");

    await user.click(screen.getByRole("button", { name: "Retry 2" }));

    await waitFor(() =>
      expect(axiosPost).toHaveBeenCalledWith(
        endpoints.testExecutions.rerunExecution(LIVE_VIEW_IDS.testExecutionId),
        {
          rerun_type: "call_and_eval",
          unfinished_only: true,
        },
      ),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });
});
