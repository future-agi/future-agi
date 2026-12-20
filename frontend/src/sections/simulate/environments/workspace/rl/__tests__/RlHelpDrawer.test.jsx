import { afterEach, describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { runsFromApi } from "src/api/rl-training/trainingRuns";

const reads = vi.hoisted(() => ({
  access: null,
  locks: null,
  lockRuns: null,
  runsRead: vi.fn(),
}));
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => reads.access,
}));
vi.mock("src/api/rl-training/support", () => ({
  useEarlierLocks: () => reads.locks,
}));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useTrainingRuns: (...args) => {
    reads.runsRead(...args);
    return reads.lockRuns;
  },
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
  afterEach(() => vi.unstubAllGlobals());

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

  it("reads a lock's runs only once its section is in view", () => {
    // Only the first lock's section is on screen.
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(callback) {
          this.callback = callback;
        }
        observe(target) {
          this.callback([
            { isIntersecting: target.textContent.startsWith("v1 ") },
          ]);
        }
        disconnect() {}
      },
    );
    reads.locks = ok(
      ["v1", "v2", "v3"].map((label) => ({
        id: label,
        label,
        lockedAt: null,
        unlockedAt: null,
      })),
    );
    reads.lockRuns = pending;
    reads.runsRead.mockClear();
    render(<RlEarlierLocksDrawer {...props} />);

    const asked = reads.runsRead.mock.calls
      .filter(([, options]) => options.enabled)
      .map(([, options]) => options.lockId);
    expect(new Set(asked)).toEqual(new Set(["v1"]));
    // Pending runs hold the no-runs line's shape, not a table, so an empty lock never shrinks.
    expect(screen.getAllByTestId("rl-lock-runs-skeleton")).toHaveLength(3);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});
