// The board page's words and states: one count, a relative time that does not
// read "0 seconds ago", a dash for a number a run did not record, and a
// sources banner with a way to fix it.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  baseBoard,
  detailUrl,
  http,
  renderBoard,
  setViewport,
} from "./board-test-kit";

vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: h } = await import("./board-http");
  return {
    ...real,
    default: { ...real.default, get: h.get, delete: h.delete, patch: h.patch },
  };
});
const toast = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("notistack", () => toast);
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({
  default: () => null,
}));

beforeEach(() => {
  vi.clearAllMocks();
  setViewport(1440);
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

// The second run has an Accuracy score but recorded no latency.
const noLatency = {
  ...baseBoard,
  rows: [
    baseBoard.rows[0],
    {
      ...baseBoard.rows[1],
      values: { "eval:acc": 0.5 },
      n: { "eval:acc": 20 },
    },
  ],
};

describe("board header words", () => {
  it("says the board was updated a moment ago, not 0 seconds ago", async () => {
    renderBoard();
    const line = await screen.findByTestId("leaderboard-updated");
    expect(line).toHaveTextContent("Updated a moment ago");
    expect(line).not.toHaveTextContent(/seconds? ago/);
  });

  it("gives one count of the ranked runs with the ranking in words", async () => {
    renderBoard();
    const counts = await screen.findByTestId("leaderboard-counts");
    expect(counts).toHaveTextContent(
      /^2 runs ranked by Accuracy, highest first$/,
    );
    expect(counts).not.toHaveTextContent("matching");
  });
});

describe("a number the run did not record", () => {
  it("shows a dash with the reason in the table, at 1440", async () => {
    renderBoard(noLatency);
    const rows = await screen.findAllByTestId("leaderboard-row");
    const cell = rows[1].querySelector("[data-col='ops:latency']");
    const dash = within(cell).getByTestId("leaderboard-not-recorded");
    expect(dash).toHaveTextContent(/^—$/);
    expect(dash).toHaveAttribute(
      "aria-label",
      "Latency wasn't recorded for this run",
    );
    expect(cell).not.toHaveTextContent("Not scored on this run");
  });

  it("shows the same dash in the run drawer", async () => {
    renderBoard(noLatency);
    fireEvent.click(
      (await screen.findAllByRole("link", { name: "claude" }))[0],
    );
    const drawer = await screen.findByTestId("leaderboard-run-drawer");
    const lat = drawer.querySelector("[data-col='ops:latency']");
    expect(
      within(lat).getByLabelText("Latency wasn't recorded for this run"),
    ).toHaveTextContent("—");
    // The reason is written out in the drawer, not only in a tooltip.
    expect(
      within(lat).getByTestId("leaderboard-run-not-recorded"),
    ).toHaveTextContent("Latency wasn't recorded for this run.");
    expect(lat).not.toHaveTextContent("Not scored on this run");
  });

  it("shows the same dash on a phone card, at 390", async () => {
    setViewport(390);
    renderBoard(noLatency);
    const cards = await screen.findAllByTestId("leaderboard-card");
    const card = cards.find((c) => c.dataset.runId === "r2");
    const lat = card.querySelector("[data-col='ops:latency']");
    expect(within(lat).getByTestId("leaderboard-not-recorded")).toHaveAttribute(
      "aria-label",
      "Latency wasn't recorded for this run",
    );
    expect(lat).not.toHaveTextContent("Not scored on this run");
  });
});

describe("sources the reader cannot open", () => {
  const withGone = { ...baseBoard, unavailable_dataset_count: 1 };

  it("says what happened, flags it beside the sources and offers Remove from this leaderboard", async () => {
    renderBoard(withGone);
    const banner = await screen.findByTestId("leaderboard-unavailable");
    expect(banner).toHaveTextContent("1 dataset you can't open");
    expect(banner).toHaveTextContent(
      "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.",
    );
    expect(banner).not.toHaveTextContent("no longer");
    expect(
      screen.getByTestId("leaderboard-unavailable-chip"),
    ).toHaveTextContent("1 dataset you can't open");
    expect(
      within(banner).getByRole("button", {
        name: "Remove from this leaderboard",
      }),
    ).toBeInTheDocument();
    expect(
      within(banner).getByRole("button", { name: "Edit datasets" }),
    ).toBeInTheDocument();
  });

  it("saves the readable sources when Remove from this leaderboard is clicked", async () => {
    http.patch.mockResolvedValue({
      data: { status: true, result: { definition: baseBoard.definition } },
    });
    renderBoard(withGone);
    const banner = await screen.findByTestId("leaderboard-unavailable");
    fireEvent.click(
      within(banner).getByRole("button", {
        name: "Remove from this leaderboard",
      }),
    );
    await waitFor(() =>
      expect(http.patch).toHaveBeenCalledWith(detailUrl, {
        dataset_ids: ["d"],
        updated_at: "2026-01-01T00:00:00Z",
      }),
    );
    await waitFor(() =>
      expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
        "Removed 1 dataset you can't open",
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });

  it("shows the reason in the banner when the sources cannot be changed", async () => {
    http.patch.mockRejectedValue({
      result:
        "Some of this leaderboard's datasets are not shared with you, so you cannot edit it.",
      statusCode: 403,
    });
    renderBoard(withGone);
    const banner = await screen.findByTestId("leaderboard-unavailable");
    fireEvent.click(
      within(banner).getByRole("button", {
        name: "Remove from this leaderboard",
      }),
    );
    expect(
      await within(banner).findByTestId("leaderboard-remove-sources-error"),
    ).toHaveTextContent("are not shared with you, so you cannot edit it.");
  });
});
