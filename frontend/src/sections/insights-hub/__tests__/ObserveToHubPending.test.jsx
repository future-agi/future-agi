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

const renderAt = (entry) =>
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route
          path="/dashboard/observe/:observeId/*"
          element={
            <ObserveToHub>
              <div>Observe project</div>
            </ObserveToHub>
          }
        />
        <Route path="/dashboard/insights/*" element={<div>hub</div>} />
      </Routes>
    </MemoryRouter>,
  );

describe("ObserveToHub while the flag is still loading", () => {
  it("waits on Observe's Insights instead of showing it and then jumping", () => {
    renderAt("/dashboard/observe/p1/insights?report=r1");
    expect(screen.getByText("loading hub flag")).toBeInTheDocument();
    expect(screen.queryByText("Observe project")).toBeNull();
    expect(screen.queryByText("hub")).toBeNull();
  });

  it("does not hold the project's other pages", () => {
    renderAt("/dashboard/observe/p1/llm-tracing");
    expect(screen.getByText("Observe project")).toBeInTheDocument();
    expect(screen.queryByText("loading hub flag")).toBeNull();
  });
});
