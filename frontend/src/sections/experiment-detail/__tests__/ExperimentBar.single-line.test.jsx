// The run tab strip draws one line under it: the bar's borderBottom. The
// theme's tab rail (MuiTabs inset shadow) on top of it doubled the stroke.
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

describe("run tab strip line", () => {
  it.each([false, true])("has no tab rail of its own (phone: %s)", (on) => {
    phone(on);
    renderBar();
    const tabs = screen.getByRole("tablist").closest(".MuiTabs-root");
    expect(window.getComputedStyle(tabs).boxShadow).toBe("none");
    expect(screen.getByTestId("experiment-bar")).toHaveStyle({
      borderBottomStyle: "solid",
    });
  });
});
