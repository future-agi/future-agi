import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// The tab invalidates its lists after a launch; this test has no query client.
vi.mock("@tanstack/react-query", async (orig) => ({
  ...(await orig()),
  useQueryClient: () => ({ invalidateQueries: vi.fn(), setQueryData: vi.fn() }),
}));
// The run's saved results; none by default, so the tab opens on a composer.
let savedAsks = [];
vi.mock("src/api/simulate-environments/runAsks", async (orig) => ({
  ...(await orig()),
  useRunAsks: () => ({
    data: { pages: [{ results: savedAsks }] },
    isLoading: false,
    error: null,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  }),
  useRunAsk: (_executionId, id) => ({
    data: savedAsks.find((ask) => ask.id === id) ?? null,
    error: null,
  }),
}));
vi.mock("../useRunCallIndex", () => ({
  default: () => ({
    count: 3,
    complete: true,
    failedIds: ["c1"],
    passedIds: ["c2", "c3"],
  }),
}));
// A result shows its id, and offers Ask again.
vi.mock("../TrialAnswersView", () => ({
  default: ({ ask, onAskAgain }) => (
    <div>
      {`answers:${ask.id}`}
      <button type="button" onClick={onAskAgain}>
        ask again
      </button>
    </div>
  ),
}));
// The composer shows the ids it was mounted with (a new hand-off must mount a
// new one), and offers its ways out: used, cancel, launch on another scope.
vi.mock("../AskTrialsComposer", async () => {
  const { useState: useMountState } = await import("react");
  const { default: PropTypes } = await import("prop-types");
  const Composer = ({ selectedIds, onSelectionUsed, onCancel, onLaunched }) => {
    const [ids] = useMountState(selectedIds);
    return (
      <div>
        {`ask composer:${ids ? ids.join(",") : "-"}`}
        {onSelectionUsed && (
          <button type="button" onClick={onSelectionUsed}>
            ask used
          </button>
        )}
        {onCancel && (
          <button type="button" onClick={onCancel}>
            cancel
          </button>
        )}
        <button type="button" onClick={() => onLaunched("a2")}>
          launch on all
        </button>
      </div>
    );
  };
  Composer.propTypes = {
    selectedIds: PropTypes.arrayOf(PropTypes.string),
    onSelectionUsed: PropTypes.func,
    onCancel: PropTypes.func,
    onLaunched: PropTypes.func,
  };
  return { default: Composer };
});

// The evaluation composer says it is open, and offers its ways out.
vi.mock("../UseEvaluationComposer", async () => {
  const { default: PropTypes } = await import("prop-types");
  const Composer = ({ onCancel, onLaunched }) => (
    <div>
      evaluation composer
      {onCancel && (
        <button type="button" onClick={onCancel}>
          evaluation cancel
        </button>
      )}
      <button type="button" onClick={() => onLaunched("a3")}>
        evaluation launched
      </button>
    </div>
  );
  Composer.propTypes = { onCancel: PropTypes.func, onLaunched: PropTypes.func };
  return { default: Composer };
});

const { default: EvaluateTab } = await import("../EvaluateTab");

const HANDED = { callIds: ["c2", "c3"], seq: 1 };
const SAVED = { id: "a1", question: "Why did it fail?" };
beforeEach(() => {
  savedAsks = [];
});
const renderTab = (props = {}) =>
  render(<EvaluateTab executionId="ex1" runLabel="Run 2" {...props} />);

// The run page as it holds a hand-off: the tab is mounted only while open, and
// the held calls clear when the tab says they were used.
function RunPage() {
  const [askFor, setAskFor] = useState(HANDED);
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen((was) => !was)}>
        switch tab
      </button>
      {open && (
        <EvaluateTab
          executionId="ex1"
          runLabel="Run 2"
          askFor={askFor}
          onAskCallsUsed={() => setAskFor(null)}
        />
      )}
    </>
  );
}

describe("EvaluateTab — calls handed over from the run's table", () => {
  // D1
  it("opens a fresh composer on the handed-over calls", () => {
    renderTab({ askFor: HANDED, onAskCallsUsed: vi.fn() });

    expect(screen.getByText("ask composer:c2,c3")).toBeInTheDocument();
  });

  // D3 (the ask composer)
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

  // D6
  it("opens on the hand-off even when the run has saved results", () => {
    savedAsks = [SAVED];
    renderTab({ askFor: HANDED, onAskCallsUsed: vi.fn() });

    expect(screen.getByText("ask composer:c2,c3")).toBeInTheDocument();
  });

  // D7
  it("a cancelled hand-off isn't opened again when the tab comes back", async () => {
    savedAsks = [SAVED];
    const user = userEvent.setup();
    render(<RunPage />);
    expect(screen.getByText("ask composer:c2,c3")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "cancel" }));
    await user.click(screen.getByRole("button", { name: "switch tab" }));
    await user.click(screen.getByRole("button", { name: "switch tab" }));

    expect(screen.getByText("answers:a1")).toBeInTheDocument();
    expect(screen.queryByText(/ask composer/)).not.toBeInTheDocument();
  });

  // D8
  it("a launch on another scope lets the hand-off go", async () => {
    const user = userEvent.setup();
    const onAskCallsUsed = vi.fn();
    renderTab({ askFor: HANDED, onAskCallsUsed });

    await user.click(screen.getByRole("button", { name: "launch on all" }));

    expect(onAskCallsUsed).toHaveBeenCalled();
  });

  // D9
  it("Ask again never gets the handed-over calls", async () => {
    savedAsks = [SAVED];
    const user = userEvent.setup();
    renderTab({ askFor: HANDED, onAskCallsUsed: vi.fn() });
    await user.click(screen.getByRole("button", { name: "cancel" }));

    await user.click(screen.getByRole("button", { name: "ask again" }));

    expect(screen.getByText("ask composer:-")).toBeInTheDocument();
  });

  // A hand-off asks with a question, so it opens the ask composer even when
  // "Use an evaluation" was showing.
  it("a hand-off opens the ask composer while Use an evaluation is showing", async () => {
    const user = userEvent.setup();
    const { rerender } = renderTab();
    await user.click(screen.getByRole("tab", { name: "Use an evaluation" }));
    expect(screen.getByText("evaluation composer")).toBeInTheDocument();

    rerender(
      <EvaluateTab
        executionId="ex1"
        runLabel="Run 2"
        askFor={HANDED}
        onAskCallsUsed={vi.fn()}
      />,
    );

    expect(screen.getByText("ask composer:c2,c3")).toBeInTheDocument();
    expect(screen.queryByText("evaluation composer")).not.toBeInTheDocument();
  });

  // Cancel in Use an evaluation is a way out too.
  it("a hand-off cancelled from Use an evaluation isn't opened again when the tab comes back", async () => {
    savedAsks = [SAVED];
    const user = userEvent.setup();
    render(<RunPage />);
    expect(screen.getByText("ask composer:c2,c3")).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Use an evaluation" }));
    expect(screen.getByText("evaluation composer")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "evaluation cancel" }));
    await user.click(screen.getByRole("button", { name: "switch tab" }));
    await user.click(screen.getByRole("button", { name: "switch tab" }));

    expect(screen.getByText("answers:a1")).toBeInTheDocument();
    expect(screen.queryByText(/composer/)).not.toBeInTheDocument();
  });
});

describe("EvaluateTab — the mode tabs over a saved result", () => {
  // A saved result is open, so no mode tab is the one showing: each opens its
  // composer.
  it("Ask a question opens the ask composer from a saved result", async () => {
    savedAsks = [SAVED];
    const user = userEvent.setup();
    renderTab();
    expect(screen.getByText("answers:a1")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Ask a question" }));

    expect(screen.getByText("ask composer:-")).toBeInTheDocument();
  });

  it("Use an evaluation opens again after its composer is cancelled", async () => {
    savedAsks = [SAVED];
    const user = userEvent.setup();
    renderTab();
    await user.click(screen.getByRole("tab", { name: "Use an evaluation" }));
    await user.click(screen.getByRole("button", { name: "evaluation cancel" }));
    expect(screen.getByText("answers:a1")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Use an evaluation" }));

    expect(screen.getByText("evaluation composer")).toBeInTheDocument();
  });

  it("Use an evaluation opens again after it launched", async () => {
    savedAsks = [SAVED, { id: "a3", question: "Scored" }];
    const user = userEvent.setup();
    renderTab();
    await user.click(screen.getByRole("tab", { name: "Use an evaluation" }));
    await user.click(
      screen.getByRole("button", { name: "evaluation launched" }),
    );
    expect(screen.getByText("answers:a3")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Use an evaluation" }));

    expect(screen.getByText("evaluation composer")).toBeInTheDocument();
  });
});
