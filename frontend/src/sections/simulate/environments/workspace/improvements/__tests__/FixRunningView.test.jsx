import { describe, it, expect, vi } from "vitest";
import { render as rtlRender, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { MemoryRouter } from "react-router-dom";

import { FIX_RUN_FIXTURES } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

import FixRunningView from "../FixRunningView";
import TrialChart from "../TrialChart";

// The trial chart reads theme.palette.data, so render with the app theme.
const appTheme = createTheme({ palette: palette("light") });
// eslint-disable-next-line react/prop-types
const AppTheme = ({ children }) => (
  <ThemeProvider theme={appTheme}>{children}</ThemeProvider>
);
const render = (ui, options) =>
  rtlRender(ui, { wrapper: AppTheme, ...options });

vi.mock("src/utils/axios", async (importOriginal) => {
  const { withFakeFixRunsApi } = await import(
    "src/api/simulate-environments/__tests__/fixtures/fixRunsApi"
  );
  return withFakeFixRunsApi(await importOriginal());
});

const byId = (id) => ({
  ...structuredClone(FIX_RUN_FIXTURES.find((f) => f.id === id)),
  environment_id: "env-1",
});

const renderView = (fix, props = {}) =>
  render(
    <MemoryRouter>
      <FixRunningView fix={fix} {...props} />
    </MemoryRouter>,
  );

describe("FixRunningView", () => {
  it("renders live writing and checking progress and links to the variations run", () => {
    const base = byId("fix-search");
    const writingFix = {
      ...base,
      state: "running",
      step: "variations",
      plan: null,
      request: {
        ...base.request,
        variations_pending: true,
        variation_parents: {},
      },
      variations_progress: {
        phase: "writing",
        target_count: 18,
        submitted_count: 7,
        written_count: 0,
        checked_count: 0,
        check_total: 0,
        elapsed_seconds: 120,
      },
    };
    const { unmount } = renderView(writingFix);
    const writingStep = within(screen.getByTestId("step-variations"));
    expect(
      writingStep.getByText("Writing variations · 7 of 18 drafted"),
    ).toBeInTheDocument();
    expect(writingStep.getByText("2 min elapsed")).toBeInTheDocument();
    expect(
      writingStep.queryByRole("link", { name: "Open variations run" }),
    ).toBeNull();
    unmount();

    renderView({
      ...writingFix,
      agent: { ...base.agent, version_number: 4 },
      check_runs: [
        {
          label: "variations",
          state: "running",
          run_id: "rt-var",
          test_execution_id: "te-var",
        },
      ],
      variations_progress: {
        phase: "checking",
        target_count: 18,
        submitted_count: 0,
        written_count: 18,
        checked_count: 9,
        check_total: 24,
        elapsed_seconds: 300,
      },
    });
    const checkingStep = within(screen.getByTestId("step-variations"));
    expect(
      checkingStep.getByText("Checking 9 of 24 scenarios on v4"),
    ).toBeInTheDocument();
    expect(
      checkingStep.getByText("Wrote 18 variations · 5 min elapsed"),
    ).toBeInTheDocument();
    expect(
      checkingStep.getByRole("link", { name: "Open variations run" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/runs/rt-var/te-var",
    );
  });

  it("links the reproduce step to the run it starts from", () => {
    renderView(byId("fix-search"), { runTestId: "rt-env" });
    expect(
      within(screen.getByTestId("step-reproduce")).getByRole("link", {
        name: "Environment Run 1",
      }),
    ).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/runs/rt-env/te-source-run-1",
    );
  });

  it("renders trials whose verdict or rate has not arrived", () => {
    const fix = byId("fix-search");
    fix.candidates[1].verdict = null;
    renderView(fix);
    expect(screen.getByTestId("candidate-2")).toHaveTextContent("Running");
    expect(screen.getAllByTestId("trial-point")).toHaveLength(1);
    expect(
      screen.getByText(
        "2 of up to 4 candidates · best so far 0% on 6 target scenarios",
      ),
    ).toBeInTheDocument();

    fix.candidates[0].verdict.target_pass_rate = null;
    const { container } = render(<TrialChart candidates={fix.candidates} />);
    expect(container.querySelector("svg")).toBeNull();
  });
});

describe("the running view's candidates", () => {
  it("uses the finished page's table: the candidate being checked leads, open", async () => {
    const user = userEvent.setup();
    renderView(byId("fix-search"));
    expect(
      screen.getAllByTestId(/^candidate-group-/).map((g) => g.dataset.testid),
    ).toEqual(["candidate-group-pending", "candidate-group-target"]);
    const running = within(screen.getByTestId("candidate-2"));
    expect(running.getByText("Running")).toBeInTheDocument();
    expect(running.getByText("↑ 34 pts")).toBeInTheDocument();
    expect(running.getByRole("link", { name: "Open run" })).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/runs/rt-fix-search/te-fix-search-c2",
    );
    // A rejected candidate sits in its check's group, folded as it is once
    // the epoch ends.
    expect(screen.queryByTestId("candidate-1")).toBeNull();
    await user.click(screen.getByTestId("candidate-group-target"));
    const rejected = within(screen.getByTestId("candidate-1"));
    // The server's change line, never the engine's note on its last round.
    expect(
      rejected.getByText("Changes instructions.md: 3 lines added, 1 removed."),
    ).toBeInTheDocument();
    expect(
      rejected.queryByText(/Escalate refused late cancellations/),
    ).toBeNull();
    expect(rejected.getByText("0%")).toBeInTheDocument();
  });

  it("says the agent was measured automatically only when the platform says so", () => {
    const measured = byId("fix-search");
    measured.request.measured_automatically = true;
    const { unmount } = renderView(measured);
    expect(screen.getByTestId("measured-notice")).toHaveTextContent(
      "Measured automatically: model, tokens and timing only. Prompts and replies are never recorded.",
    );
    unmount();

    // A read without the field, or with it false, shows no notice.
    const missing = byId("fix-search");
    delete missing.request.measured_automatically;
    renderView(missing);
    expect(screen.queryByTestId("measured-notice")).toBeNull();
  });
});

describe("TrialChart", () => {
  it("draws one point per trial and labels the best", () => {
    render(<TrialChart candidates={byId("fix-ready-archive").candidates} />);
    expect(screen.getAllByTestId("trial-point")).toHaveLength(3);
    expect(
      screen.getByText(
        /^pass rate on the target scenarios · Candidate 3 · winner/,
      ),
    ).toBeInTheDocument();
  });

  it("shows no arrow when the best trial did not move the pass rate", () => {
    const [trial] = byId("fix-search").candidates;
    trial.verdict.target_pass_rate = [0.5, 0.5];
    render(<TrialChart candidates={[trial]} />);
    const lead = screen.getByText(/^pass rate on the target scenarios/);
    expect(lead).toHaveTextContent(
      "Candidate 1 · best so far · no change from the agent before the change, on the same scenarios",
    );
    expect(lead).not.toHaveTextContent(/[▲▼]/);
  });
});

describe("queue banner in FixSteps", () => {
  it("renders queue rank, reason, and estimated wait for queued epochs", () => {
    const queued = byId("fix-queued");
    queued.queue = {
      position: 1,
      ahead: 0,
      reason: "platform_capacity",
      estimated_wait_seconds: 900,
    };
    renderView(queued);
    const banner = screen.getByTestId("epoch-queue-banner");
    expect(banner).toHaveTextContent("Next in line");
    expect(banner).toHaveTextContent("Waiting for platform capacity.");
    expect(screen.getByTestId("epoch-queue-wait")).toHaveTextContent(
      "Est. ~15 min wait",
    );
  });

  it("renders org_limit queue copy and hides banner when running", () => {
    const queued = byId("fix-queued");
    queued.queue = {
      position: 2,
      ahead: 1,
      reason: "org_limit",
      estimated_wait_seconds: null,
    };
    const { unmount } = renderView(queued);
    const banner = screen.getByTestId("epoch-queue-banner");
    expect(banner).toHaveTextContent("Queued · #2 in line");
    expect(banner).toHaveTextContent(
      "Waiting for one of your running epochs to finish.",
    );
    expect(screen.queryByTestId("epoch-queue-wait")).toBeNull();
    unmount();

    renderView(byId("fix-search"));
    expect(screen.queryByTestId("epoch-queue-banner")).toBeNull();
  });
});
