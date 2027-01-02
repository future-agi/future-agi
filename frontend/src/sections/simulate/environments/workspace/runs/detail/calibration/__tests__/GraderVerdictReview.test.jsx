import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import GraderVerdictReview from "../GraderVerdictReview";

const setMutate = vi.fn();
const clearMutate = vi.fn();
const state = { overrides: [] };
const accessState = { canRun: true, canEdit: true };

vi.mock("src/api/simulate-environments/runCalibration", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/runCalibration",
  );
  return {
    VERDICT_OPTIONS: actual.VERDICT_OPTIONS,
    useVerdictOverrides: () => ({
      data: state.overrides,
    }),
    useSetVerdictOverride: () => ({ mutate: setMutate, isPending: false }),
    useClearVerdictOverride: () => ({ mutate: clearMutate, isPending: false }),
  };
});

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => accessState,
}));

const EVALS = [
  { id: "grader-1", name: "Politeness", passed: true },
  { id: "grader-2", name: "Accuracy", passed: false },
];

describe("GraderVerdictReview", () => {
  beforeEach(() => {
    setMutate.mockReset();
    clearMutate.mockReset();
    state.overrides = [];
    accessState.canRun = true;
  });

  it("renders nothing on a run that cannot be reviewed", () => {
    render(
      <GraderVerdictReview
        executionId="run-1"
        callId="call-1"
        evals={EVALS}
        reviewable={false}
      />,
    );
    expect(screen.queryByTestId("grader-verdict-review")).toBeNull();
  });

  it("shows each grader's verdict and sets yours", async () => {
    render(
      <GraderVerdictReview
        executionId="run-1"
        callId="call-1"
        evals={EVALS}
        reviewable
      />,
    );
    const row = screen.getByTestId("verdict-row-grader-1");
    expect(within(row).getByText("Grader: Passed")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("verdict-row-grader-2")).getByText(
        "Grader: Failed",
      ),
    ).toBeInTheDocument();

    await userEvent.click(within(row).getByRole("button", { name: "Fail" }));
    expect(setMutate).toHaveBeenCalledWith(
      { callId: "call-1", graderKey: "grader-1", verdict: "fail", note: "" },
      expect.any(Object),
    );
  });

  it("never carries a note typed on one call over to the next call", async () => {
    state.overrides = ["call-1", "call-2"].map((callId) => ({
      call_execution_id: callId,
      grader_key: "grader-1",
      verdict: "pass",
      note: "",
      is_mine: true,
    }));
    const review = (callId) => (
      <GraderVerdictReview
        executionId="run-1"
        callId={callId}
        evals={EVALS}
        reviewable
      />
    );
    const { rerender } = render(review("call-1"));
    await userEvent.type(
      screen.getByRole("textbox", { name: "Verdict note" }),
      "about call one",
    );

    // Next call: the drawer keeps this list mounted, with the same graders.
    rerender(review("call-2"));
    const note = screen.getByRole("textbox", { name: "Verdict note" });
    expect(note).toHaveValue("");

    setMutate.mockClear();
    await userEvent.click(note);
    await userEvent.tab();
    expect(setMutate).not.toHaveBeenCalled();
  });

  it("shows your saved verdict and clears it", async () => {
    state.overrides = [
      {
        call_execution_id: "call-1",
        grader_key: "grader-2",
        verdict: "pass",
        note: "the answer was right",
        is_mine: true,
      },
      // Someone else's verdict, and one on another call, are not yours here.
      {
        call_execution_id: "call-1",
        grader_key: "grader-1",
        verdict: "fail",
        note: "",
        is_mine: false,
      },
      {
        call_execution_id: "call-9",
        grader_key: "grader-1",
        verdict: "fail",
        note: "",
        is_mine: true,
      },
    ];
    render(
      <GraderVerdictReview
        executionId="run-1"
        callId="call-1"
        evals={EVALS}
        reviewable
      />,
    );
    const row = screen.getByTestId("verdict-row-grader-2");
    expect(within(row).getByRole("button", { name: "Pass" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      within(row).getByDisplayValue("the answer was right"),
    ).toBeInTheDocument();
    const other = screen.getByTestId("verdict-row-grader-1");
    expect(within(other).queryByRole("button", { name: "Clear" })).toBeNull();

    await userEvent.click(within(row).getByRole("button", { name: "Clear" }));
    expect(clearMutate).toHaveBeenCalledWith(
      { callId: "call-1", graderKey: "grader-2" },
      expect.any(Object),
    );
  });

  it("is read-only for a viewer", () => {
    accessState.canRun = false;
    render(
      <GraderVerdictReview
        executionId="run-1"
        callId="call-1"
        evals={EVALS}
        reviewable
      />,
    );
    const row = screen.getByTestId("verdict-row-grader-1");
    expect(within(row).getByRole("button", { name: "Pass" })).toBeDisabled();
  });
});
