import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { runsFromApi } from "src/api/rl-training/trainingRuns";

const reads = vi.hoisted(() => ({
  access: null,
  locks: null,
  lockRuns: null,
}));
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => reads.access,
}));
vi.mock("src/api/rl-training/support", () => ({
  useEarlierLocks: () => reads.locks,
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRuns: () => reads.lockRuns,
}));

const { default: RlGradingDrawer } = await import("../RlGradingDrawer");
const { default: RlEarlierLocksDrawer } = await import(
  "../RlEarlierLocksDrawer"
);

const ok = (data) => ({ data, isPending: false, isLoadingError: false });
const pending = { data: undefined, isPending: true, isLoadingError: false };
const failed = (refetch) => ({
  data: undefined,
  isPending: false,
  isLoadingError: true,
  refetch,
});
const props = { envId: "env-1", open: true, onClose: () => {} };
const runRow = {
  run_ref: "tr_1",
  kind: "labelled",
  trains: "agent",
  name: "rebook-ppo-1",
  state: "finished",
  attempts: 12,
  training_pass_rate: 0.5,
  held_out: null,
};

describe("RL help drawers", () => {
  it("walks a pass, a fail and a not-scored attempt with the lock's reward version", async () => {
    reads.access = ok({
      locked: true,
      lock: { rewardVersion: "futureagi.reward.v1" },
    });
    const { rerender } = render(<RlGradingDrawer {...props} />);
    expect(
      screen.getByText(/reward futureagi.reward.v1 · plus each rule/),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Not scored" }));
    expect(screen.getByText("None")).toBeInTheDocument();
    expect(screen.getByText(/never sent as 0/)).toBeInTheDocument();

    reads.access = ok({ locked: false, lock: null });
    rerender(<RlGradingDrawer {...props} />);
    expect(
      screen.getByText("Lock versions first, so rewards stay comparable."),
    ).toBeInTheDocument();
  });

  it("lists the earlier locks locks/ sends, with loading, error and empty states", async () => {
    reads.locks = pending;
    const { rerender } = render(<RlEarlierLocksDrawer {...props} />);
    expect(screen.getByTestId("rl-locks-skeleton")).toBeInTheDocument();

    const refetch = vi.fn();
    reads.locks = failed(refetch);
    rerender(<RlEarlierLocksDrawer {...props} />);
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);

    // this year, so the dates show without a year
    const year = new Date().getFullYear();
    reads.locks = ok([
      {
        id: "l1",
        label: "2026.11.1",
        lockedAt: `${year}-11-01T10:00:00Z`,
        unlockedAt: `${year}-11-09T10:00:00Z`,
      },
    ]);
    // The lock's own runs, runs/?lock=l1.
    reads.lockRuns = ok(
      runsFromApi({ count: 1, named_count: 1, results: [runRow] }),
    );
    rerender(<RlEarlierLocksDrawer {...props} />);
    expect(screen.getByText("2026.11.1 · Nov 1 – Nov 9")).toBeInTheDocument();
    expect(screen.getByText("rebook-ppo-1").closest("tr")).toHaveTextContent(
      "Done",
    );

    reads.locks = ok([]);
    rerender(<RlEarlierLocksDrawer {...props} />);
    expect(screen.getByText(/^No earlier locks/)).toBeInTheDocument();
  });
});
