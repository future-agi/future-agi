/* eslint-disable react/prop-types */
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import RlCostLine from "../RlCostLine";
import { RlNewKeyDialog } from "../RlKeyDialogs";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const envState = {
  lockedRelease: {
    version: "v1",
    at: "2026-12-01T10:00:00.000Z",
    splits: { train: ["a", "b", "c"], test: ["d"] },
  },
};

describe("cost of a training run", () => {
  it("shows train tasks × attempts × credits, and the attempts are the user's", () => {
    const patch = vi.fn();
    render(<RlCostLine envState={envState} patch={patch} />);
    expect(screen.getByText("≈ 720 credits per run")).toBeInTheDocument();
    expect(screen.getByText("· 3 train tasks ×")).toBeInTheDocument();
    expect(screen.getByText("attempts × 12 credits each")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Attempts per task"), {
      target: { value: "10" },
    });
    expect(patch).toHaveBeenCalledWith({ rlAttemptsPerTask: 10 });
  });
  it("can't be changed without a patch (a viewer)", () => {
    render(<RlCostLine envState={envState} patch={null} />);
    expect(screen.getByLabelText("Attempts per task")).toBeDisabled();
  });
});

describe("new key popup", () => {
  it("says the key works on every RL environment in the workspace", () => {
    render(
      <RlNewKeyDialog
        apiKey="fi_rl_x"
        secretKey="fi_sk_y"
        onClose={() => {}}
      />,
    );
    expect(
      screen.getByText(/works on every RL environment in this/),
    ).toBeInTheDocument();
  });
});
