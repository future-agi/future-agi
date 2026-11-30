import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import PlanFactRows from "../PlanFactRows";

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: vi.fn(),
}));
// The Evaluations tab's picker: here only whether it opened, and its close.
vi.mock("../../evals/AddEvaluationDrawer", () => {
  function Picker({ onClose }) {
    return (
      <button type="button" onClick={onClose}>
        Close picker
      </button>
    );
  }
  Picker.propTypes = { onClose: PropTypes.func };
  return { default: Picker };
});

const ENV = { id: "env-1", surface: "chat" };
const EVALS = [{ name: "conversation_coherence" }];

describe("PlanFactRows", () => {
  beforeEach(() => {
    vi.mocked(useSimulationAccess).mockReturnValue({ canEdit: true });
  });

  it("opens the Evaluations tab's picker from the plan and closes back to it", async () => {
    const user = userEvent.setup();
    render(<PlanFactRows env={ENV} evaluations={EVALS} />);
    expect(screen.getByText("conversation_coherence")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Add" }));
    await user.click(screen.getByRole("button", { name: "Close picker" }));
    expect(screen.queryByRole("button", { name: "Close picker" })).toBeNull();
    expect(screen.getByText("conversation_coherence")).toBeInTheDocument();
  });

  it("offers no Add to someone who can't edit the environment", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({ canEdit: false });
    render(<PlanFactRows env={ENV} evaluations={[]} />);
    expect(screen.getByText("None added yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
  });
});
