import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { useAddSuggestedEvaluation } from "src/api/simulate-environments/environments";
import PlanFactRows from "../PlanFactRows";

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: vi.fn(),
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useAddSuggestedEvaluation: vi.fn(),
}));
// The Evaluations tab's picker: here only whether it opened, and its close.
vi.mock("../../evals/AddEvaluationDrawer", () => {
  function Picker({ onClose }: { onClose?: () => void }) {
    return (
      <button type="button" onClick={onClose}>
        Close picker
      </button>
    );
  }
  return { default: Picker };
});

const ENV = { id: "env-1", surface: "chat" };
const EVALS = [{ name: "conversation_coherence" }];
type Access = ReturnType<typeof useSimulationAccess>;
const mutateAsync = vi.fn();

describe("PlanFactRows", () => {
  beforeEach(() => {
    vi.mocked(useSimulationAccess).mockReturnValue({ canEdit: true } as Access);
    mutateAsync.mockReset().mockResolvedValue({});
    vi.mocked(useAddSuggestedEvaluation).mockReturnValue({
      mutateAsync,
      isPending: false,
    } as unknown as ReturnType<typeof useAddSuggestedEvaluation>);
  });

  it("adds a suggested evaluation to the environment in one click", async () => {
    const user = userEvent.setup();
    render(
      <PlanFactRows
        env={ENV}
        evaluations={[]}
        suggestedEvaluations={[
          { name: "task_completion", required: true, pass_threshold: 0.8 },
        ]}
      />,
    );
    expect(screen.queryByText("None added")).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Add task_completion" }),
    );
    expect(mutateAsync).toHaveBeenCalledWith({
      id: "env-1",
      name: "task_completion",
      required: true,
      passThreshold: 0.8,
    });
  });

  it("opens the Evaluations tab's picker from the plan and closes back to it", async () => {
    const user = userEvent.setup();
    render(<PlanFactRows env={ENV} evaluations={EVALS} />);
    expect(screen.getByText("conversation_coherence")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add evaluation" }));
    await user.click(screen.getByRole("button", { name: "Close picker" }));
    expect(screen.queryByRole("button", { name: "Close picker" })).toBeNull();
    expect(screen.getByText("conversation_coherence")).toBeInTheDocument();
  });

  it("offers no Add or suggestions to someone who can't edit the environment", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
    } as Access);
    render(
      <PlanFactRows
        env={ENV}
        evaluations={[]}
        suggestedEvaluations={[{ name: "task_completion" }]}
      />,
    );
    expect(screen.getByText("None added")).toBeInTheDocument();
    expect(screen.queryByText("task_completion")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add evaluation" })).toBeNull();
  });

  it("names the agent's workers, not the environment's actors, and opens where they're listed", async () => {
    const user = userEvent.setup();
    const onViewWorkers = vi.fn();
    render(
      <PlanFactRows
        env={{
          ...ENV,
          testSubject: { name: "Refunds desk" },
          workers: [
            { id: "refund", display_name: "Refunds" },
            { id: "billing", display_name: "Billing" },
          ],
        }}
        onViewWorkers={onViewWorkers}
      />,
    );
    expect(screen.getByText("Refunds desk + 2 workers")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "View workers" }));
    expect(onViewWorkers).toHaveBeenCalled();
  });

  it("renders the Random seed field with plain-language helper text and tooltip, allowing empty", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<PlanFactRows seed={{ seed: "", onChange }} />);

    const input = screen.getByRole("textbox", { name: "Random seed" });
    expect(input).toBeVisible();
    expect(input).toHaveValue("");
    expect(
      screen.getByText(
        "Use the same number to get the same variations in every run. Leave empty for new variations each time.",
      ),
    ).toBeVisible();
    const infoButton = screen.getByRole("button", {
      name: "About the random seed",
    });
    expect(infoButton).toBeInTheDocument();
    await user.hover(infoButton);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Runs with seed 42 start every scenario from the same world data, so results can be compared fairly. Replies from the agent and the simulated user can still differ.",
    );

    await user.type(input, "42");
    expect(onChange).toHaveBeenCalled();
  });

  it("distinguishes required vs optional added evaluations and displays configured pass thresholds", async () => {
    const user = userEvent.setup();
    render(
      <PlanFactRows
        env={ENV}
        evaluations={[
          {
            id: "eval-req",
            name: "task_completion",
            required: true,
            optional: false,
            pass_threshold: 0.7,
          },
          {
            id: "eval-opt",
            name: "tone_quality",
            required: false,
            optional: true,
            pass_threshold: 0.5,
          },
          {
            id: "eval-zero",
            name: "zero_floor",
            required: false,
            optional: true,
            pass_threshold: 0,
          },
          { name: "legacy_eval" },
        ]}
      />,
    );

    const row = screen.getByTestId("run-evaluations");
    expect(screen.getByText("task_completion")).toBeInTheDocument();
    expect(screen.getByText("tone_quality")).toBeInTheDocument();
    expect(screen.getByText("zero_floor")).toBeInTheDocument();
    expect(screen.getByText("legacy_eval")).toBeInTheDocument();

    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(1);
    expect(screen.getByTestId("required-eval-marker")).toHaveTextContent(
      "Required",
    );
    expect(screen.getAllByTestId("optional-eval-marker")).toHaveLength(2);
    expect(screen.getByText("pass ≥ 70%")).toBeInTheDocument();
    expect(screen.getByText("pass ≥ 50%")).toBeInTheDocument();
    expect(screen.getByText("pass ≥ 0%")).toBeInTheDocument();

    const requiredChip = screen
      .getByText("task_completion")
      .closest(".MuiChip-root");
    const optionalChip = screen
      .getByText("tone_quality")
      .closest(".MuiChip-root");
    expect(requiredChip).toHaveClass("MuiChip-outlined");
    expect(optionalChip).toHaveClass("MuiChip-filled");

    await user.hover(screen.getByText("task_completion"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "task_completion · Required · pass ≥ 70% · A failing score fails the conversation, even when its sub-goals pass.",
    );

    const legacyChip = screen.getByText("legacy_eval").closest(".MuiChip-root");
    expect(legacyChip).toHaveTextContent("legacy_eval");
    expect(row.querySelectorAll(".MuiChip-label")).toHaveLength(4);
  });

  it("says an evaluation never fails the conversation only when the server marks it optional", async () => {
    const user = userEvent.setup();
    const tone = { id: "eval-tone", name: "tone", pass_threshold: 0.5 };
    const { rerender } = render(
      <PlanFactRows
        env={ENV}
        evaluations={[{ ...tone, required: false, optional: false }]}
      />,
    );

    expect(screen.queryByTestId("optional-eval-marker")).toBeNull();
    await user.hover(screen.getByText("tone"));
    expect((await screen.findByRole("tooltip")).textContent).toBe(
      "tone · pass ≥ 50%",
    );

    rerender(
      <PlanFactRows
        env={ENV}
        evaluations={[{ ...tone, required: false, optional: true }]}
      />,
    );
    expect(screen.getByTestId("optional-eval-marker")).toHaveTextContent(
      "Optional",
    );
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      "tone · Optional · pass ≥ 50% · The score is shown but never fails the conversation.",
    );
  });
});
