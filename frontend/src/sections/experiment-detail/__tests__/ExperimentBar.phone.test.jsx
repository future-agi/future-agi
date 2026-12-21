// The run tab strip on a 390 px phone: the tabs scroll sideways instead of
// clipping, and the focused run's line sits on its own row below them.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";
import ExperimentBar from "../ExperimentBar";

vi.mock("src/api/develop/r4", () => ({
  useRunActivity: () => ({ data: undefined }),
}));
vi.mock("src/api/develop/runs", () => ({
  useExperimentDetail: () => ({ data: undefined }),
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/sections/common/Runs/RunProvenance", () => ({
  default: () => <span>Uploaded results · SDK</span>,
}));
vi.mock("src/sections/common/Connect/RunConnectionStrip", () => ({
  default: () => null,
}));
vi.mock("../resultSurfaceGate", () => ({
  claimedResultSurfaceShown: () => true,
}));

const phone = (on) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: on && /max-width/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

const FOCUSED = { run_id: "r2", label: "#2", config: {} };

function renderBar() {
  return renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/develop/:dataset/compare/summary"
        element={
          <ExperimentBar
            basePath="/dashboard/develop/ds/compare"
            focusRun={FOCUSED}
          />
        }
      />
    </Routes>,
    { route: "/dashboard/develop/ds/compare/summary" },
  );
}

beforeEach(() => vi.clearAllMocks());
afterEach(cleanup);

describe("run tab strip on a phone", () => {
  it("scrolls the tabs sideways so none is clipped", () => {
    phone(true);
    renderBar();
    const tabs = screen.getByRole("tablist").closest(".MuiTabs-root");
    expect(tabs.querySelector(".MuiTabs-scrollableX")).not.toBeNull();
    ["Data", "Matrix", "Paths", "Summary"].forEach((name) =>
      expect(screen.getByRole("tab", { name })).toBeInTheDocument(),
    );
  });

  it("puts the focused run's line on its own row below the tabs", () => {
    phone(true);
    renderBar();
    const bar = screen.getByTestId("experiment-bar");
    expect(getComputedStyle(bar).flexDirection).toBe("column");
    expect(screen.getByText("#2")).toBeVisible();
    expect(screen.getByText("Uploaded results · SDK")).toBeVisible();
  });

  it("keeps the tabs and the run line on one row on a desktop", () => {
    phone(false);
    renderBar();
    const bar = screen.getByTestId("experiment-bar");
    expect(getComputedStyle(bar).flexDirection).toBe("row");
    const tabs = screen.getByRole("tablist").closest(".MuiTabs-root");
    expect(tabs.querySelector(".MuiTabs-scrollableX")).toBeNull();
  });
});
