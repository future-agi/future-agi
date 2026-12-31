import { describe, it, expect } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { AgentTypeCell, LastRunCell } from "../components/environmentTableCells";
import { NOT_PROVIDED } from "../myEnvironments.constants";

const cell = (value) => render(<AgentTypeCell getValue={() => value} />);

describe("AgentTypeCell", () => {
  it("labels a known modality", () => {
    cell("voice");
    expect(screen.getByText("Voice")).toBeInTheDocument();
  });

  it("labels the text modality as Chat", () => {
    cell("text");
    expect(screen.getByText("Chat")).toBeInTheDocument();
  });

  it("shows Not identified for a missing type instead of defaulting to Chat", () => {
    cell(undefined);
    expect(screen.getByText("Not identified")).toBeInTheDocument();
    expect(screen.queryByText("Chat")).toBeNull();
  });

  it("shows Not identified for an unrecognised type", () => {
    cell("some_backend_type_we_dont_map");
    expect(screen.getByText("Not identified")).toBeInTheDocument();
    expect(screen.queryByText("Chat")).toBeNull();
  });
});

describe("LastRunCell", () => {
  const renderLastRun = (lastRun) =>
    render(<LastRunCell row={{ original: { lastRun } }} />);

  it("shows Not run yet when lastRun is null or NOT_PROVIDED", () => {
    const { unmount } = renderLastRun(null);
    expect(screen.getByText("Not run yet")).toBeInTheDocument();
    unmount();

    renderLastRun(NOT_PROVIDED);
    expect(screen.getByText("Not run yet")).toBeInTheDocument();
  });

  it("shows the pass rate and tooltip when the newest run has a graded pass rate", async () => {
    renderLastRun({
      rate: 75,
      ordinal: 4,
      status: "completed",
      runState: "finished",
      lastCompleted: { rate: 75, ordinal: 4 },
    });
    const rate = screen.getByText("75%");
    expect(rate).toBeInTheDocument();
    fireEvent.mouseOver(rate);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Run 4 · calls passed",
    );
  });

  it("shows both the last completed pass rate and Stop requested status instead of a bare dash while stopping", async () => {
    renderLastRun({
      rate: null,
      ordinal: 3,
      status: "cancelling",
      runState: "stop_requested",
      lastCompleted: { rate: 80, ordinal: 2 },
    });

    expect(screen.getByText("80%")).toBeInTheDocument();
    const badge = screen.getByText("Stop requested");
    expect(badge).toBeInTheDocument();
    expect(screen.queryByText("-")).toBeNull();

    fireEvent.mouseOver(badge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Run 3 · Stop requested · Last completed: Run 2 (80%)",
    );
  });

  it("shows Cancelled status alongside last completed pass rate when the newest run was cancelled", () => {
    renderLastRun({
      rate: null,
      ordinal: 3,
      status: "cancelled",
      runState: "cancelled",
      lastCompleted: { rate: 62.5, ordinal: 2 },
    });

    expect(screen.getByText("62.5%")).toBeInTheDocument();
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    expect(screen.queryByText("-")).toBeNull();
  });

  it("shows the run status badge when the first run is running or stopped with no prior completed run", async () => {
    const { unmount } = renderLastRun({
      rate: null,
      ordinal: 1,
      status: "running",
      runState: "running",
      lastCompleted: null,
    });
    const running = screen.getByText("Running");
    expect(running).toBeInTheDocument();
    expect(screen.queryByText("-")).toBeNull();
    fireEvent.mouseOver(running);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Run 1 · Running",
    );
    unmount();

    renderLastRun({
      rate: null,
      ordinal: 1,
      status: "cancelled",
      runState: "stopped",
      lastCompleted: null,
    });
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    expect(screen.queryByText("-")).toBeNull();
  });

  it("keeps a dash when a run has no rate, no active/cancelled status, and no prior completed run", () => {
    renderLastRun({
      rate: null,
      ordinal: 2,
      status: null,
      runState: null,
      lastCompleted: null,
    });
    expect(screen.getByText("-")).toBeInTheDocument();
    expect(screen.queryByText("Not run yet")).toBeNull();
  });
});
