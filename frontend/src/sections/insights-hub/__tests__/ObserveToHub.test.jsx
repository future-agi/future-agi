import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import ObserveToHub from "../ObserveToHub";
import { setInsightsHubOverride } from "../insightsHubFlag";
import { HUB_TABS } from "../insightsHubLinks";

// Where the router ended up, and the state it carried.
function Landed() {
  const { pathname, search, hash, state } = useLocation();
  return (
    <div>
      <div data-testid="at">{`${pathname}${search}${hash}`}</div>
      <div data-testid="state">{JSON.stringify(state ?? null)}</div>
    </div>
  );
}

const renderAt = (entry) =>
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route
          path="/dashboard/observe/:observeId/insights"
          element={
            <ObserveToHub tab={HUB_TABS.REPORTS}>
              <div>Observe insights page</div>
            </ObserveToHub>
          }
        />
        <Route
          path="/dashboard/observe/:observeId/ask"
          element={
            <ObserveToHub tab={HUB_TABS.ASK}>
              <div>Observe ask page</div>
            </ObserveToHub>
          }
        />
        <Route path="/dashboard/insights/*" element={<Landed />} />
      </Routes>
    </MemoryRouter>,
  );

describe("ObserveToHub", () => {
  afterEach(() => {
    cleanup();
    setInsightsHubOverride(null);
  });

  it("renders Observe's page while the hub is off", () => {
    setInsightsHubOverride(false);
    renderAt("/dashboard/observe/p1/insights?report=r1&tab=insights");
    expect(screen.getByText("Observe insights page")).toBeInTheDocument();
    expect(screen.queryByTestId("at")).toBeNull();
  });

  it("opens the project's Reports in the hub, keeping the report it named", () => {
    setInsightsHubOverride(true);
    renderAt(
      "/dashboard/observe/p1/insights?report=r1&run=u2&category=c3&example=e4&tab=insights#top",
    );
    expect(screen.queryByText("Observe insights page")).toBeNull();
    expect(screen.getByTestId("at")).toHaveTextContent(
      "/dashboard/insights/p1/reports?report=r1&run=u2&category=c3&example=e4#top",
    );
  });

  it("opens the project's Ask in the hub, keeping the run and the hand-off", () => {
    setInsightsHubOverride(true);
    renderAt("/dashboard/observe/p1/ask?new=1&seed=k1&unit=sessions&tab=sessions");
    expect(screen.queryByText("Observe ask page")).toBeNull();
    expect(screen.getByTestId("at")).toHaveTextContent(
      "/dashboard/insights/p1/ask?new=1&seed=k1&unit=sessions",
    );
  });

  it("opens the hub's tab with no query when Observe's had only its tab", () => {
    setInsightsHubOverride(true);
    renderAt("/dashboard/observe/p1/insights?tab=insights");
    expect(screen.getByTestId("at").textContent).toBe(
      "/dashboard/insights/p1/reports",
    );
  });

  it("keeps the navigation state", () => {
    setInsightsHubOverride(true);
    render(
      <MemoryRouter
        initialEntries={[
          { pathname: "/dashboard/observe/p1/ask", state: { from: "traces" } },
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/observe/:observeId/ask"
            element={
              <ObserveToHub tab={HUB_TABS.ASK}>
                <div>Observe ask page</div>
              </ObserveToHub>
            }
          />
          <Route path="/dashboard/insights/*" element={<Landed />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("state")).toHaveTextContent('{"from":"traces"}');
  });
});
