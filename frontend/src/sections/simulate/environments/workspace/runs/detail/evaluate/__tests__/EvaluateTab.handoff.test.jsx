import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// The tab invalidates its lists after a launch; this test has no query client.
vi.mock("@tanstack/react-query", async (orig) => ({
  ...(await orig()),
  useQueryClient: () => ({ invalidateQueries: vi.fn(), setQueryData: vi.fn() }),
}));
vi.mock("src/api/simulate-environments/runAsks", async (orig) => ({
  ...(await orig()),
  // No saved results yet, so the tab opens on a composer.
  useRunAsks: () => ({
    data: { pages: [{ results: [] }] },
    isLoading: false,
    error: null,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  }),
  useRunAsk: () => ({ data: null, error: null }),
}));
vi.mock("../useRunCallIndex", () => ({
  default: () => ({
    count: 3,
    complete: true,
    failedIds: ["c1"],
    passedIds: ["c2", "c3"],
  }),
}));
vi.mock("../TrialAnswersView", () => ({ default: () => null }));
// The composer shows the ids it was given, and offers a way to say they were used.
vi.mock("../AskTrialsComposer", () => ({
  default: ({ selectedIds, onSelectionUsed }) => (
    <div>
      {`ask composer:${selectedIds ? selectedIds.join(",") : "-"}`}
      {onSelectionUsed && (
        <button type="button" onClick={onSelectionUsed}>
          ask used
        </button>
      )}
    </div>
  ),
}));

const { default: EvaluateTab } = await import("../EvaluateTab");

const HANDED = { callIds: ["c2", "c3"], seq: 1 };
const renderTab = (props = {}) =>
  render(<EvaluateTab executionId="ex1" runLabel="Run 2" {...props} />);

describe("EvaluateTab — calls handed over from the run's table", () => {
  // D1
  it("opens a fresh composer on the handed-over calls", () => {
    renderTab({ askFor: HANDED, onAskCallsUsed: vi.fn() });

    expect(screen.getByText("ask composer:c2,c3")).toBeInTheDocument();
  });

  // D3 (the ask composer; "Use an evaluation" isn't on this base yet)
  it("says the calls were used once the composer launches on them", async () => {
    const user = userEvent.setup();
    const onAskCallsUsed = vi.fn();
    renderTab({ askFor: HANDED, onAskCallsUsed });

    await user.click(screen.getByRole("button", { name: "ask used" }));

    expect(onAskCallsUsed).toHaveBeenCalledTimes(1);
  });

  // D4
  it("a new hand-off opens a fresh composer on the new calls", () => {
    const { rerender } = renderTab({ askFor: HANDED, onAskCallsUsed: vi.fn() });

    rerender(
      <EvaluateTab
        executionId="ex1"
        runLabel="Run 2"
        askFor={{ callIds: ["c1"], seq: 2 }}
        onAskCallsUsed={vi.fn()}
      />,
    );

    expect(screen.getByText("ask composer:c1")).toBeInTheDocument();
  });

  // D5 (guard: passes on the base)
  it("gives the composer no calls when none were handed over", () => {
    renderTab();

    expect(screen.getByText("ask composer:-")).toBeInTheDocument();
  });
});
