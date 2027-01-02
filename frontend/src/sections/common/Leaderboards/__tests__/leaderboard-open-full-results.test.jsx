// Open full results from the run drawer: the drawer is gone before the next
// page loads (also on a phone), and the link carries the board as the page
// Back returns to.
import React, { Suspense, lazy, useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const BOARD_PATH = "/dashboard/develop/leaderboards/b1";

const board = {
  columns: [
    {
      key: "eval:acc",
      name: "Accuracy",
      output_type: "pass_fail",
      higher_is_better: true,
    },
  ],
  rows: [
    {
      run_id: "r2",
      label: "#2",
      name: "claude · long",
      experiment_id: null,
      dataset_id: "d1",
      dataset: "Alpha",
      tags: [],
      rank: 1,
      values: { "eval:acc": 0.9 },
      n: { "eval:acc": 20 },
    },
  ],
  unranked: [],
};

function setWidth(width) {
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
}

// The next page is a lazy route that is still loading, as in the app.
const LoadingPage = lazy(() => new Promise(() => {}));

function BoardWithDrawer() {
  const [run, setRun] = useState(board.rows[0]);
  return (
    <div data-testid="board-page">
      <LeaderboardRunDrawer
        board={board}
        run={run}
        onClose={() => setRun(null)}
      />
    </div>
  );
}

function renderBoard() {
  return render(
    <MemoryRouter initialEntries={[`${BOARD_PATH}?sort=acc`]}>
      <Routes>
        <Route path={BOARD_PATH} element={<BoardWithDrawer />} />
        <Route
          path="*"
          element={
            <Suspense fallback={<div>Loading this page…</div>}>
              <LoadingPage />
            </Suspense>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => setWidth(1440));
afterEach(cleanup);

describe("Open full results", () => {
  it("links back to the board it was opened from", () => {
    renderBoard();
    const link = screen.getByRole("link", { name: "Open full results" });
    const href = new URL(link.getAttribute("href"), "http://x");
    expect(href.pathname).toBe("/dashboard/develop/d1/compare/data");
    expect(href.searchParams.get("runs")).toBe("r2");
    expect(href.searchParams.get("from")).toBe(`${BOARD_PATH}?sort=acc`);
  });

  it("focuses experiment-backed runs via baseline= without setting drawer run=", () => {
    const expRow = { ...board.rows[0], experiment_id: "exp-1" };
    render(
      <MemoryRouter initialEntries={[`${BOARD_PATH}?sort=acc`]}>
        <Routes>
          <Route
            path={BOARD_PATH}
            element={
              <LeaderboardRunDrawer
                board={{ ...board, rows: [expRow] }}
                run={expRow}
                onClose={() => {}}
              />
            }
          />
        </Routes>
      </MemoryRouter>,
    );
    const link = screen.getByRole("link", { name: "Open full results" });
    const href = new URL(link.getAttribute("href"), "http://x");
    expect(href.pathname).toBe("/dashboard/develop/experiment/exp-1/data");
    expect(href.searchParams.get("baseline")).toBe("r2");
    expect(href.searchParams.get("run")).toBeNull();
    expect(href.searchParams.get("from")).toBe(`${BOARD_PATH}?sort=acc`);
  });

  for (const width of [1440, 390]) {
    it(`removes the drawer before the next page loads at ${width} px`, () => {
      setWidth(width);
      renderBoard();
      expect(screen.getByTestId("leaderboard-run-drawer")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("link", { name: "Open full results" }));
      expect(screen.getByText("Loading this page…")).toBeInTheDocument();
      expect(screen.queryByTestId("leaderboard-run-drawer")).toBeNull();
    });
  }

  it("keeps the drawer open on a ctrl or cmd click (a new tab)", () => {
    renderBoard();
    const link = screen.getByRole("link", { name: "Open full results" });
    link.addEventListener("click", (e) => e.preventDefault());
    fireEvent.click(link, { metaKey: true });
    expect(screen.getByTestId("leaderboard-run-drawer")).toBeInTheDocument();
  });
});
