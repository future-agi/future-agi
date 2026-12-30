import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import OptimizationRunsList from "../OptimizationRunsList";

const RUN = {
  id: "opt-1",
  name: "Refund prompt",
  status: "completed",
  optimiserLabel: "GEPA",
  trials: 3,
};

describe("OptimizationRunsList", () => {
  it("opens a run from the keyboard", async () => {
    const user = userEvent.setup();
    const onOpen = vi.fn();
    render(<OptimizationRunsList runs={[RUN]} onOpen={onOpen} />);
    await user.tab();
    expect(screen.getByRole("button", { name: /Refund prompt/ })).toHaveFocus();
    await user.keyboard("{Enter}");
    await user.keyboard(" ");
    expect(onOpen.mock.calls).toEqual([[RUN], [RUN]]);
  });
});
