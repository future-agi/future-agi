// While Paths is not in this release, the tab is one plain notice, not a
// disabled form: it says what Paths will do and opens Matrix, the tab that
// answers the question today (with Side by side from a Matrix row). No run
// picker, Compare with, view switch, Filter or settings control is shown.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";

// Every read stays pending: the test is about what the tab shows.
const http = vi.hoisted(() => ({
  get: vi.fn(() => new Promise(() => {})),
  post: vi.fn(() => new Promise(() => {})),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));

vi.mock("src/launch/absentPathGuard", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    absentTemplateOf: (url, ...rest) =>
      /^\/model-hub\/r4\/runs\/[^/]+\/paths\/?(?:\?|$)/.test(String(url))
        ? "/model-hub/r4/runs/{run_id}/paths/"
        : actual.absentTemplateOf(url, ...rest),
  };
});

import PathsView from "../PathsView";

const SEARCH = "?runs=run-a,run-b&baseline=run-b&cand=run-a";

const renderPaths = (path = "/dashboard/develop/d1/compare/paths") =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={[`${path}${SEARCH}`]}>
        <PathsView
          datasetId="d1"
          experimentId="e1"
          runIds={["run-a", "run-b"]}
          baselineId="run-b"
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

const launchBuild = () =>
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  vi.clearAllMocks();
});

describe("Paths tab while it is not in this release", () => {
  it("shows one notice saying what Paths will do, with no disabled controls", async () => {
    launchBuild();
    renderPaths();
    await settle();

    const view = screen.getByTestId("paths-view");
    expect(screen.getByTestId("paths-not-in-release").textContent).toBe(
      "Not available in this release",
    );
    expect(view).toHaveTextContent(/Paths will group/);
    expect(view).toHaveTextContent(/Side by side/);

    // No dead form: no toolbar controls, no fieldset, nothing disabled.
    expect(screen.queryByTestId("paths-run")).toBeNull();
    expect(screen.queryByTestId("paths-compare")).toBeNull();
    expect(screen.queryByRole("button", { name: "Graph" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Table" })).toBeNull();
    expect(screen.queryByText("Filter")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Columns and graph labels" }),
    ).toBeNull();
    expect(view.querySelector("fieldset")).toBeNull();
    expect(
      view.querySelectorAll(":disabled, [aria-disabled='true']"),
    ).toHaveLength(0);
  });

  it("opens Matrix for the same runs from the notice", async () => {
    launchBuild();
    renderPaths();
    await settle();

    const link = within(screen.getByTestId("paths-view")).getByRole("link", {
      name: "Open Matrix",
    });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/develop/d1/compare/matrix${SEARCH}`,
    );
  });

  it("opens the experiment's own Matrix from the experiment Paths page", async () => {
    launchBuild();
    renderPaths("/dashboard/develop/experiment/e1/paths");
    await settle();

    expect(screen.getByRole("link", { name: "Open Matrix" })).toHaveAttribute(
      "href",
      `/dashboard/develop/experiment/e1/matrix${SEARCH}`,
    );
  });
});
