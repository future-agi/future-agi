import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

// PostHog is still loading this organization's flags: the answer is not in.
vi.mock("../insightsHubFlag", () => ({
  useInsightsHubFlag: () => ({ enabled: false, ready: false }),
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading hub flag</div>,
}));

import ObserveToHub from "../ObserveToHub";

describe("ObserveToHub while the flag is still loading", () => {
  it("waits instead of showing Observe's page and then jumping", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/observe/p1/insights?report=r1"]}>
        <Routes>
          <Route
            path="/dashboard/observe/:observeId/insights"
            element={
              <ObserveToHub tab="reports">
                <div>Observe insights page</div>
              </ObserveToHub>
            }
          />
          <Route path="/dashboard/insights/*" element={<div>hub</div>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText("loading hub flag")).toBeInTheDocument();
    expect(screen.queryByText("Observe insights page")).toBeNull();
    expect(screen.queryByText("hub")).toBeNull();
  });
});
