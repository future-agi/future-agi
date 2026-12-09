// Sorted by another column: the phone cards say what their numbers mean and
// offer Reset sort, and the board's count line stops naming the ranking order
// while the rows show a different one (at 390 and at 1440).
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { renderBoard, setViewport } from "./board-test-kit";

vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: h } = await import("./board-http");
  return {
    ...real,
    default: { ...real.default, get: h.get, delete: h.delete, patch: h.patch },
  };
});
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({
  default: () => null,
}));

const RANKED = /^2 runs ranked by Accuracy, highest first$/;
const cardOrder = () =>
  screen.getAllByTestId("leaderboard-card").map((c) => c.dataset.runId);
const search = () => new URLSearchParams(window.location.search);

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState(null, "", "/");
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

describe("the board on a phone, at 390", () => {
  beforeEach(() => setViewport(390));

  it("says what the card numbers mean", async () => {
    renderBoard();
    const key = await screen.findByTestId("leaderboard-rank-key");
    expect(key).toHaveTextContent(/^# is rank by Accuracy$/);
    const first = screen.getAllByTestId("leaderboard-card")[0];
    expect(within(first).getByLabelText("Rank 1")).toHaveTextContent(/^#1$/);
    // In ranking order there is nothing to reset.
    expect(screen.queryByTestId("leaderboard-sort-reset")).toBeNull();
    expect(screen.getByTestId("leaderboard-counts")).toHaveTextContent(RANKED);
  });

  it("offers Reset sort and drops the stale ranking words while sorted by another column", async () => {
    renderBoard();
    fireEvent.click(await screen.findByTestId("leaderboard-sort-chip"));
    const sheet = screen.getByTestId("leaderboard-sort-sheet");
    fireEvent.click(
      within(sheet)
        .getAllByTestId("leaderboard-sort-option")
        .find(
          (o) => o.dataset.column === "ops:latency" && o.dataset.dir === "asc",
        ),
    );
    const reset = await screen.findByTestId("leaderboard-sort-reset");
    // The chip uses the desktop sort line's words.
    expect(screen.getByTestId("leaderboard-sort-chip")).toHaveTextContent(
      /^Sorted by Latency, fastest first$/,
    );
    expect(reset).toHaveTextContent(/^Reset sort$/);
    expect(reset).toHaveAttribute("role", "button");
    expect(cardOrder()).toEqual(["r2", "r1"]);
    expect(screen.getByTestId("leaderboard-rank-key")).toHaveTextContent(
      /^# is rank by Accuracy$/,
    );
    const counts = screen.getByTestId("leaderboard-counts");
    expect(counts).toHaveTextContent(/^2 runs$/);
    expect(counts).not.toHaveTextContent("ranked by");

    fireEvent.click(reset);
    await waitFor(() =>
      expect(screen.queryByTestId("leaderboard-sort-reset")).toBeNull(),
    );
    expect(cardOrder()).toEqual(["r1", "r2"]);
    expect(search().get("sort")).toBeNull();
    expect(screen.getByTestId("leaderboard-counts")).toHaveTextContent(RANKED);
  });
});

describe("the board at 1440", () => {
  beforeEach(() => setViewport(1440));

  it("keeps one order on screen: the sort line, not the ranking words", async () => {
    renderBoard();
    const header = (
      await screen.findAllByTestId("leaderboard-sort-header")
    ).find((el) => el.dataset.column === "ops:latency");
    fireEvent.click(header);
    expect(
      await screen.findByTestId("leaderboard-sort-line"),
    ).toHaveTextContent(
      "Sorted by Latency, fastest first · # is rank by Accuracy · Reset sort",
    );
    const counts = screen.getByTestId("leaderboard-counts");
    expect(counts).toHaveTextContent(/^2 runs$/);
    expect(counts).not.toHaveTextContent("ranked by");
  });
});
