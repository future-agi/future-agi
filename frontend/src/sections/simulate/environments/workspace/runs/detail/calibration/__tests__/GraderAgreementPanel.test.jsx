import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import GraderAgreementPanel from "../GraderAgreementPanel";

const regradeMutate = vi.fn();
const state = { graders: [], error: null };
const accessState = { canRun: true, canEdit: true };

vi.mock("src/api/simulate-environments/runCalibration", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/runCalibration",
  );
  return {
    percent: actual.percent,
    kappaText: actual.kappaText,
    useGraderAgreement: () => ({
      data: state.error ? undefined : state.graders,
      isLoading: false,
      isError: Boolean(state.error),
      error: state.error,
    }),
    useRegradeLabelledCalls: () => ({
      mutate: regradeMutate,
      isPending: false,
    }),
  };
});

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => accessState,
}));

const POLITENESS = {
  grader_key: "grader-1",
  name: "Politeness",
  eval_config_id: "grader-1",
  regradable: true,
  labelled: 10,
  labelled_calls: 10,
  not_applicable: 1,
  unscored: 0,
  agreement_rate: 0.7,
  cohens_kappa: 0.4,
  baseline_label: "pass",
  baseline_rate: 0.6,
};

describe("GraderAgreementPanel", () => {
  beforeEach(() => {
    regradeMutate.mockReset();
    accessState.canRun = true;
    state.graders = [POLITENESS];
    state.error = null;
  });

  it("says why agreement is refused, such as a plan without it", () => {
    state.error = {
      statusCode: 403,
      message: "Agreement metrics need a paid plan.",
    };
    render(<GraderAgreementPanel executionId="run-1" reviewable />);
    expect(
      screen.getByText("Agreement metrics need a paid plan."),
    ).toBeVisible();
  });

  it("falls back to a plain sentence when the refusal has none", () => {
    state.error = { message: "Network Error" };
    render(<GraderAgreementPanel executionId="run-1" reviewable />);
    expect(screen.getByText("Couldn't load grader agreement.")).toBeVisible();
  });

  it("renders nothing on a run that cannot be reviewed", () => {
    render(<GraderAgreementPanel executionId="run-1" reviewable={false} />);
    expect(screen.queryByTestId("grader-agreement-panel")).toBeNull();
  });

  it("shows labelled count, agreement, kappa and the baseline per grader", () => {
    render(<GraderAgreementPanel executionId="run-1" reviewable />);
    const row = screen.getByTestId("agreement-row-grader-1");
    expect(within(row).getByText("Politeness")).toBeInTheDocument();
    expect(within(row).getByText("10")).toBeInTheDocument();
    expect(within(row).getByText("70%")).toBeInTheDocument();
    expect(within(row).getByText("0.40")).toBeInTheDocument();
    expect(within(row).getByText("60% (always pass)")).toBeInTheDocument();
    expect(within(row).getByText("1 N/A")).toBeInTheDocument();
  });

  it("shows a dash when kappa is undefined", () => {
    state.graders = [
      {
        ...POLITENESS,
        labelled: 0,
        labelled_calls: 0,
        agreement_rate: null,
        cohens_kappa: null,
        baseline_rate: null,
        baseline_label: null,
      },
    ];
    render(<GraderAgreementPanel executionId="run-1" reviewable />);
    const row = screen.getByTestId("agreement-row-grader-1");
    expect(within(row).getAllByText("—")).toHaveLength(3);
    expect(
      within(row).getByRole("button", { name: "Re-grade labelled calls" }),
    ).toBeDisabled();
  });

  it("re-grades the labelled calls after confirming and shows the new agreement", async () => {
    regradeMutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({
        regraded_calls: ["a", "b"],
        failed_calls: [],
        before: { agreement_rate: 0.5, cohens_kappa: 0 },
        after: { agreement_rate: 1, cohens_kappa: 1 },
      }),
    );
    render(<GraderAgreementPanel executionId="run-1" reviewable />);
    await userEvent.click(
      screen.getByRole("button", { name: "Re-grade labelled calls" }),
    );
    expect(screen.getByText(/The agent is not run again/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Re-grade" }));
    expect(regradeMutate).toHaveBeenCalledWith(
      { graderKey: "grader-1" },
      expect.any(Object),
    );
    expect(screen.getByTestId("regrade-result")).toHaveTextContent(
      "Politeness: graded 2 labelled calls again. Agreement 50% → 100%, kappa 0.00 → 1.00.",
    );
  });

  it("hides re-grade for a grader that is not one of the run's evaluations", () => {
    state.graders = [{ ...POLITENESS, regradable: false }];
    render(<GraderAgreementPanel executionId="run-1" reviewable />);
    expect(
      screen.queryByRole("button", { name: "Re-grade labelled calls" }),
    ).toBeNull();
  });
});
