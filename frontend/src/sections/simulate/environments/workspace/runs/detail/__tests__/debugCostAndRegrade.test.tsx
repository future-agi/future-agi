import { describe, it, expect, vi, beforeEach, type Mock } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import type { ReactNode } from "react";

import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { debugFailuresTooltip, formatCredits } from "../debugCostTooltip";

const runEvaluationsAgain = vi.fn();
vi.mock(
  "src/api/simulate-environments/harnessEnvironments",
  async (importOriginal) => ({
    ...(await importOriginal<Record<string, unknown>>()),
    runEvaluationsAgain: (...args: unknown[]) => runEvaluationsAgain(...args),
  }),
);

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  enqueueSnackbar: (...args: unknown[]) => enqueueSnackbar(...args),
}));

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: vi.fn(),
}));

const { default: TestRepairedBanner } = await import("../TestRepairedBanner");
const { default: ToolCheckWarningNote } = await import(
  "../fixmyagent/ToolCheckWarningNote"
);

const theme = createTheme({
  palette: {
    status: {
      warning: {
        bg: "#FFF7ED",
        fg: "#B45309",
        border: "#F59E0B",
        solid: "#D97706",
      },
    },
  } as Record<string, unknown>,
});

function renderWithProviders(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>{ui}</QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  runEvaluationsAgain.mockReset();
  enqueueSnackbar.mockReset();
  (useSimulationAccess as unknown as Mock).mockReturnValue({
    canRun: true,
    canEdit: true,
  });
});

describe("debugFailuresTooltip (A2)", () => {
  it("formats whole and fractional credits cleanly", () => {
    expect(formatCredits(0.5)).toBe("0.5");
    expect(formatCredits(24)).toBe("24");
    expect(formatCredits(1240.4)).toBe("1,240");
  });

  it("shows refusal reason ahead of cost estimate", () => {
    expect(
      debugFailuresTooltip({
        canRun: true,
        live: false,
        debugBlocked: "You need at least 15 connected calls to debug failures.",
        analysis: {
          cost: {
            status: "estimated",
            credits: 8,
            creditsMax: 24,
            callsCount: 16,
            alreadyRun: false,
          },
        },
      }),
    ).toBe("You need at least 15 connected calls to debug failures.");
  });

  it("shows estimated range before running and free-to-view once run", () => {
    expect(
      debugFailuresTooltip({
        canRun: true,
        live: false,
        debugBlocked: null,
        analysis: {
          isWorking: false,
          cost: {
            status: "estimated",
            credits: 8,
            creditsMax: 24,
            callsCount: 16,
            alreadyRun: false,
          },
        },
      }),
    ).toBe("Estimated 8–24 credits · 16 calls");

    expect(
      debugFailuresTooltip({
        canRun: true,
        live: false,
        debugBlocked: null,
        analysis: {
          isWorking: false,
          cost: {
            status: "actual",
            credits: 14,
            creditsMax: null,
            callsCount: 16,
            alreadyRun: true,
          },
        },
      }),
    ).toBe("Already analysed · free to view");

    expect(
      debugFailuresTooltip({
        canRun: true,
        live: false,
        debugBlocked: null,
        analysis: {
          isWorking: true,
          cost: {
            status: "estimated",
            credits: 8,
            creditsMax: 24,
            callsCount: 16,
            alreadyRun: true,
          },
        },
      }),
    ).toBe("Analysis in progress · free to view");
  });

  it("returns empty string on OSS (unavailable), live runs, or viewers", () => {
    expect(
      debugFailuresTooltip({
        canRun: true,
        live: false,
        debugBlocked: null,
        analysis: {
          cost: {
            status: "unavailable",
            credits: null,
            creditsMax: null,
            callsCount: 16,
            alreadyRun: false,
          },
        },
      }),
    ).toBe("");
    expect(
      debugFailuresTooltip({
        canRun: false,
        live: false,
        debugBlocked: null,
        analysis: {
          cost: {
            status: "estimated",
            credits: 8,
            creditsMax: 24,
            callsCount: 16,
            alreadyRun: false,
          },
        },
      }),
    ).toBe("");
  });
});

describe("TestRepairedBanner (A6)", () => {
  it("renders repaired evals with credit preview and triggers re-grade", async () => {
    runEvaluationsAgain.mockResolvedValue({ call_execution_count: 12 });
    const user = userEvent.setup();

    renderWithProviders(
      <TestRepairedBanner
        envId="env-1"
        executionId="ex-1"
        canRegrade
        regradeAvailable={{
          changedEvals: [{ id: "eval-1", name: "Policy Check" }],
          toolEvaluationAdded: false,
          regradeCallCount: 12,
          scenarioCount: 4,
          estimatedCredits: 24,
        }}
      />,
    );

    expect(screen.getByTestId("test-repaired-banner")).toBeVisible();
    expect(
      screen.getByText(/Test repaired since this run/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/Policy Check changed/i)).toBeInTheDocument();
    expect(
      screen.getByText(/4 scenarios from saved calls/i),
    ).toBeInTheDocument();

    const btn = screen.getByTestId("test-repaired-regrade-btn");
    expect(btn).toHaveTextContent("Re-grade · ≈ 24 credits");
    await user.click(btn);

    expect(runEvaluationsAgain).toHaveBeenCalledWith("env-1", "ex-1", [
      "eval-1",
    ]);
  });

  it("triggers tool-only re-grade when only tool-call evaluation was turned on", async () => {
    runEvaluationsAgain.mockResolvedValue({ call_execution_count: 6 });
    const user = userEvent.setup();

    renderWithProviders(
      <TestRepairedBanner
        envId="env-1"
        executionId="ex-1"
        canRegrade
        regradeAvailable={{
          changedEvals: [],
          toolEvaluationAdded: true,
          regradeCallCount: 6,
          scenarioCount: 2,
          estimatedCredits: null,
        }}
      />,
    );

    const btn = screen.getByTestId("test-repaired-regrade-btn");
    expect(btn).toHaveTextContent("Re-grade");
    await user.click(btn);

    expect(runEvaluationsAgain).toHaveBeenCalledWith("env-1", "ex-1", [], {
      enableToolEvaluation: true,
    });
  });

  it("surfaces 409 RegradeAlreadyRunning refusal cleanly", async () => {
    runEvaluationsAgain.mockRejectedValue({
      statusCode: 409,
      detail: "Grading is already running on this run.",
    });
    const user = userEvent.setup();

    renderWithProviders(
      <TestRepairedBanner
        envId="env-1"
        executionId="ex-1"
        canRegrade
        regradeAvailable={{
          changedEvals: [{ id: "eval-1", name: "Policy Check" }],
          toolEvaluationAdded: false,
          regradeCallCount: 4,
          scenarioCount: 2,
          estimatedCredits: 8,
        }}
      />,
    );

    await user.click(screen.getByTestId("test-repaired-regrade-btn"));

    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Grading is already running on this run.",
      { variant: "error" },
    );
  });
});

describe("ToolCheckWarningNote (A4)", () => {
  const warning = {
    kind: "tool_evaluation_disabled" as const,
    affectedCallIds: ["c1", "c2"],
    affectedCallCount: 2,
    affectedGoals: ["issue_refund"],
    message: "2 calls passed their checks, but may not have done the work.",
    estimatedRegradeCredits: 20,
    regradeCallCount: 10,
  };

  it("renders heuristic warning and triggers tool-only re-grade with enableToolEvaluation=true", async () => {
    runEvaluationsAgain.mockResolvedValue({ call_execution_count: 10 });
    const onViewCalls = vi.fn();
    const onRegraded = vi.fn();
    const user = userEvent.setup();

    renderWithProviders(
      <ToolCheckWarningNote
        envId="env-1"
        executionId="ex-1"
        warning={warning}
        canRegrade
        onViewCalls={onViewCalls}
        onRegraded={onRegraded}
      />,
    );

    expect(screen.getByTestId("tool-check-scoring-warning")).toBeVisible();
    expect(screen.getByText(/may not have done the work/i)).toBeInTheDocument();

    const regradeBtn = screen.getByTestId("tool-check-regrade-btn");
    expect(regradeBtn).toHaveTextContent(
      "Turn on tool-call checks and re-grade · ≈ 20 credits",
    );

    await user.click(screen.getByTestId("tool-check-view-calls-btn"));
    expect(onViewCalls).toHaveBeenCalledWith(["c1", "c2"]);

    await user.click(regradeBtn);
    expect(runEvaluationsAgain).toHaveBeenCalledWith("env-1", "ex-1", [], {
      enableToolEvaluation: true,
    });
    expect(onRegraded).toHaveBeenCalledTimes(1);
  });

  it("handles 409 conflict without closing the drawer", async () => {
    runEvaluationsAgain.mockRejectedValue({
      statusCode: 409,
      detail: "Grading is already running on this run.",
    });
    const onRegraded = vi.fn();
    const user = userEvent.setup();

    renderWithProviders(
      <ToolCheckWarningNote
        envId="env-1"
        executionId="ex-1"
        warning={warning}
        canRegrade
        onRegraded={onRegraded}
      />,
    );

    await user.click(screen.getByTestId("tool-check-regrade-btn"));

    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Grading is already running on this run.",
      { variant: "error" },
    );
    expect(onRegraded).not.toHaveBeenCalled();
  });
});
