import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import {
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
  useSearchParams,
} from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import ObserveToHub from "../ObserveToHub";
import { setInsightsHubOverride } from "../insightsHubFlag";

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

// Like ObservePage: it writes `tab=` to the address when it mounts, which
// is what pulled a redirect made from inside it back to Observe.
function ObserveProject() {
  const [, setSearchParams] = useSearchParams();
  React.useEffect(() => {
    setSearchParams({ tab: "insights" }, { replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <div>
      <div>Observe project</div>
      <Outlet />
    </div>
  );
}

const renderAt = (entry) =>
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route
          path="/dashboard/observe/:observeId"
          element={
            <ObserveToHub>
              <ObserveProject />
            </ObserveToHub>
          }
        >
          <Route path="insights" element={<div>Observe insights page</div>} />
          <Route path="ask" element={<div>Observe ask page</div>} />
          <Route path="llm-tracing" element={<div>Observe traces</div>} />
        </Route>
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
    expect(screen.queryByText("Observe project")).toBeNull();
    expect(screen.getByTestId("at")).toHaveTextContent(
      "/dashboard/insights/p1/reports?report=r1&run=u2&category=c3&example=e4#top",
    );
  });

  it("opens the project's Ask in the hub, keeping the run and the hand-off", () => {
    setInsightsHubOverride(true);
    renderAt(
      "/dashboard/observe/p1/ask?new=1&seed=k1&unit=sessions&tab=sessions",
    );
    expect(screen.queryByText("Observe project")).toBeNull();
    expect(screen.getByTestId("at")).toHaveTextContent(
      "/dashboard/insights/p1/ask?new=1&seed=k1&unit=sessions",
    );
  });

  it("opens the hub's tab with no query when Observe's had only its tab", () => {
    setInsightsHubOverride(true);
    renderAt("/dashboard/observe/p1/insights/?tab=insights");
    expect(screen.getByTestId("at").textContent).toBe(
      "/dashboard/insights/p1/reports",
    );
  });

  it("leaves the project's other pages in Observe", () => {
    setInsightsHubOverride(true);
    renderAt("/dashboard/observe/p1/llm-tracing?tab=traces");
    expect(screen.getByText("Observe project")).toBeInTheDocument();
    expect(screen.getByText("Observe traces")).toBeInTheDocument();
    expect(screen.queryByTestId("at")).toBeNull();
  });

  it("keeps the navigation state", () => {
    setInsightsHubOverride(true);
    renderAt({
      pathname: "/dashboard/observe/p1/ask",
      state: { from: "traces" },
    });
    expect(screen.getByTestId("state")).toHaveTextContent('{"from":"traces"}');
  });
});
