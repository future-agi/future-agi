// While the Paths tab says "Not available in this release", it shows no
// toolbar at all (run picker, Compare with, Graph · Sankey · Table, Filter,
// view settings), so no dead control invites a click. Outside that state the
// same controls are shown and live.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";

// Every read stays pending: the test is about the toolbar only.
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

const renderPaths = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter
        initialEntries={["/dashboard/develop/experiment/e1/paths?pmode=graph"]}
      >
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

const controls = () => [
  screen.getByTestId("paths-run"),
  screen.getByTestId("paths-compare"),
  screen.getByRole("button", { name: "Graph" }),
  screen.getByRole("button", { name: "Sankey" }),
  screen.getByRole("button", { name: "Table" }),
  screen.getByText("Filter").closest("button"),
  screen.getByRole("button", { name: "Columns and graph labels" }),
];

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  vi.clearAllMocks();
});

describe("Paths toolbar while the tab is not in this release", () => {
  it("shows none of the toolbar controls", async () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    renderPaths();
    await settle();

    expect(screen.getByTestId("paths-not-in-release")).toBeVisible();
    expect(screen.queryByTestId("paths-run")).toBeNull();
    expect(screen.queryByTestId("paths-compare")).toBeNull();
    for (const name of ["Graph", "Sankey", "Table", "Columns and graph labels"])
      expect(screen.queryByRole("button", { name })).toBeNull();
    expect(screen.queryByText("Filter")).toBeNull();
  });
});

describe("Paths toolbar when the tab is available", () => {
  it("keeps the compare, view, filter and settings controls live", async () => {
    setLaunchOverrideForTest({
      launch: false,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    renderPaths();
    await settle();

    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
    const [, ...rest] = controls();
    for (const el of rest) expect(el).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Table" }));
    expect(screen.getByRole("button", { name: "Table" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });
});
