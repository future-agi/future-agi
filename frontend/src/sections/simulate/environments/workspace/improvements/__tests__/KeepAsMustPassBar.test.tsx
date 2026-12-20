import type { ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import { fixtureFixRun } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";

const amendMock = vi.hoisted(() => ({
  mutateAsync: vi.fn(),
  isPending: false,
}));

const scenarioRowsMock = vi.hoisted(() =>
  vi.fn(() => ({
    before: [
      { sourceScenarioKey: "late-cancel", harnessOutcomeStatus: "failed" },
      { sourceScenarioKey: "refund-window", harnessOutcomeStatus: "failed" },
    ],
    after: [
      { sourceScenarioKey: "late-cancel", harnessOutcomeStatus: "passed" },
      { sourceScenarioKey: "refund-window", harnessOutcomeStatus: "passed" },
    ],
    isLoading: false,
    isError: false,
  })),
);

vi.mock("src/api/simulate-environments/scenariosHooks", () => ({
  useAmendScenarios: () => amendMock,
}));

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    useFixScenarioRows: scenarioRowsMock,
  };
});

const { default: KeepAsMustPassBar } = await import("../KeepAsMustPassBar");

const appTheme = createTheme({
  palette: { ...palette("light"), mode: "light" },
});

function renderBar(ui: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <ThemeProvider theme={appTheme}>
      <QueryClientProvider client={client}>
        <SnackbarProvider>{ui}</SnackbarProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  amendMock.mutateAsync.mockReset().mockResolvedValue({
    receipts: [{ scenario: "late-cancel", outcome: "applied" }],
  });
  amendMock.isPending = false;
  scenarioRowsMock.mockReset().mockReturnValue({
    before: [
      { sourceScenarioKey: "late-cancel", harnessOutcomeStatus: "failed" },
      { sourceScenarioKey: "refund-window", harnessOutcomeStatus: "failed" },
    ],
    after: [
      { sourceScenarioKey: "late-cancel", harnessOutcomeStatus: "passed" },
      { sourceScenarioKey: "refund-window", harnessOutcomeStatus: "passed" },
    ],
    isLoading: false,
    isError: false,
  });
});

describe("KeepAsMustPassBar (C7)", () => {
  it("renders nothing when the winner is not shipped yet", () => {
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi;
    const { container } = renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("offers Keep as must-pass after PR opened, amends scenarios with must_pass=true, and shows confirmed state", async () => {
    const user = userEvent.setup();
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi;
    fix.request = {
      ...fix.request,
      target_scenario_keys: ["late-cancel", "refund-window"],
    };
    const winner = fix.candidates!.find((c) => c.outcome === "winner")!;
    winner.pull_request_url = "https://github.com/acme/agent/pull/42";

    renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(screen.getByTestId("keep-as-must-pass-bar")).toHaveTextContent(
      "Keep 2 scenarios from this Epoch as must-pass",
    );

    await user.click(screen.getByRole("button", { name: "Keep as must-pass" }));
    await waitFor(() => expect(amendMock.mutateAsync).toHaveBeenCalledTimes(1));
    expect(amendMock.mutateAsync).toHaveBeenCalledWith({
      rework: false,
      changes: [
        {
          op: "set_field",
          scenarios: ["late-cancel", "refund-window"],
          field: "must_pass",
          value: true,
        },
      ],
    });
    expect(
      await screen.findByText("Kept 2 scenarios from this Epoch as must-pass"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Keep as must-pass" }),
    ).not.toBeInTheDocument();
  });

  it("also appears when an uploaded agent winner is made default", () => {
    const fix = structuredClone(
      fixtureFixRun("fix-ready-shipped"),
    ) as AgentFixRunDetailApi;
    renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(screen.getByTestId("keep-as-must-pass-bar")).toBeInTheDocument();
  });

  it("sends only fixed non-variation target scenarios and displays that exact count", async () => {
    const user = userEvent.setup();
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi;
    fix.request = {
      ...fix.request,
      target_scenario_keys: [
        "late-cancel",
        "still-failing-target",
        "held-back-fixed",
        "late-cancel-var-1",
      ],
      held_back_scenario_keys: ["held-back-fixed"],
      variation_parents: { "late-cancel-var-1": "late-cancel" },
    };
    const winner = fix.candidates!.find((c) => c.outcome === "winner")!;
    winner.pull_request_url = "https://github.com/acme/agent/pull/42";

    scenarioRowsMock.mockReturnValue({
      before: [
        { sourceScenarioKey: "late-cancel", harnessOutcomeStatus: "failed" },
        {
          sourceScenarioKey: "still-failing-target",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "held-back-fixed",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "late-cancel-var-1",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "other-non-target",
          harnessOutcomeStatus: "failed",
        },
      ],
      after: [
        { sourceScenarioKey: "late-cancel", harnessOutcomeStatus: "passed" },
        {
          sourceScenarioKey: "still-failing-target",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "held-back-fixed",
          harnessOutcomeStatus: "passed",
        },
        {
          sourceScenarioKey: "late-cancel-var-1",
          harnessOutcomeStatus: "passed",
        },
        {
          sourceScenarioKey: "other-non-target",
          harnessOutcomeStatus: "passed",
        },
      ],
      isLoading: false,
      isError: false,
    });

    renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(screen.getByTestId("keep-as-must-pass-bar")).toHaveTextContent(
      "Keep 1 scenario from this Epoch as must-pass",
    );

    await user.click(screen.getByRole("button", { name: "Keep as must-pass" }));
    await waitFor(() => expect(amendMock.mutateAsync).toHaveBeenCalledTimes(1));
    expect(amendMock.mutateAsync).toHaveBeenCalledWith({
      rework: false,
      changes: [
        {
          op: "set_field",
          scenarios: ["late-cancel"],
          field: "must_pass",
          value: true,
        },
      ],
    });
    expect(
      await screen.findByText("Kept 1 scenario from this Epoch as must-pass"),
    ).toBeInTheDocument();
  });

  it("hides the bar when zero non-variation target scenarios were fixed", () => {
    const fix = structuredClone(
      fixtureFixRun("fix-ready-github"),
    ) as AgentFixRunDetailApi;
    fix.request = {
      ...fix.request,
      target_scenario_keys: ["still-failing-target", "late-cancel-var-1"],
      held_back_scenario_keys: ["held-back-fixed"],
      variation_parents: { "late-cancel-var-1": "late-cancel" },
    };
    const winner = fix.candidates!.find((c) => c.outcome === "winner")!;
    winner.pull_request_url = "https://github.com/acme/agent/pull/42";

    scenarioRowsMock.mockReturnValue({
      before: [
        {
          sourceScenarioKey: "still-failing-target",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "late-cancel-var-1",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "held-back-fixed",
          harnessOutcomeStatus: "failed",
        },
      ],
      after: [
        {
          sourceScenarioKey: "still-failing-target",
          harnessOutcomeStatus: "failed",
        },
        {
          sourceScenarioKey: "late-cancel-var-1",
          harnessOutcomeStatus: "passed",
        },
        {
          sourceScenarioKey: "held-back-fixed",
          harnessOutcomeStatus: "passed",
        },
      ],
      isLoading: false,
      isError: false,
    });

    const { container } = renderBar(<KeepAsMustPassBar fix={fix} />);
    expect(container).toBeEmptyDOMElement();
    expect(amendMock.mutateAsync).not.toHaveBeenCalled();
  });

  it("renders nothing while scenario outcomes are loading or errored", () => {
    const fix = structuredClone(
      fixtureFixRun("fix-ready-shipped"),
    ) as AgentFixRunDetailApi;
    scenarioRowsMock.mockReturnValue({
      before: [],
      after: [],
      isLoading: true,
      isError: false,
    });

    const { container: loadingContainer } = renderBar(
      <KeepAsMustPassBar fix={fix} />,
    );
    expect(loadingContainer).toBeEmptyDOMElement();

    scenarioRowsMock.mockReturnValue({
      before: [],
      after: [],
      isLoading: false,
      isError: true,
    });

    const { container: errorContainer } = renderBar(
      <KeepAsMustPassBar fix={fix} />,
    );
    expect(errorContainer).toBeEmptyDOMElement();
  });
});
