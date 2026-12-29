import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import LeaderboardTable from "../LeaderboardTable";
import { EMPTY_BOARD_SENTENCES } from "../emptyReason";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: Boolean(max) && width <= Number(max[1]),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

const emptyBoard = (reason) => ({
  definition: { id: "b", sort: { column: "ops:cost", dir: "asc" } },
  datasets: [{ id: "d", name: "Old experiments" }],
  columns: [{ key: "ops:cost", name: "Cost", unit: "USD" }],
  rows: [],
  unranked: [],
  empty_reason: reason,
});

const LEGACY =
  "This dataset's experiments were created before runs were tracked. Re-run one to rank it here.";

afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

describe.each([
  ["desktop table", 1280],
  ["phone cards", 375],
])("empty leaderboard (%s)", (_label, width) => {
  it("explains a legacy-only dataset", () => {
    setViewport(width);
    render(<LeaderboardTable board={emptyBoard("legacy_only")} />);
    expect(screen.getByTestId("leaderboard-empty")).toHaveTextContent(LEGACY);
  });

  it.each(["no_runs", "filter_mismatch"])("explains %s", (reason) => {
    setViewport(width);
    render(<LeaderboardTable board={emptyBoard(reason)} />);
    expect(screen.getByTestId("leaderboard-empty")).toHaveTextContent(
      EMPTY_BOARD_SENTENCES[reason],
    );
  });

  it("keeps the match sentence when the server sends no reason", () => {
    setViewport(width);
    render(<LeaderboardTable board={emptyBoard(undefined)} />);
    expect(screen.getByTestId("leaderboard-empty")).toHaveTextContent(
      EMPTY_BOARD_SENTENCES.filter_mismatch,
    );
  });
});
