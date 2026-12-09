// Simulate a deployment without the now-served run paths route. The tab
// stays as one notice (no toolbar), and no paths request leaves while the
// route is absent.
// Outside a launch build the same fixture keeps reading paths.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";

// Every read stays pending: the test is about which requests are sent.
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

const RUN = "run-a";
const PATHS_URL = `/model-hub/r4/runs/${RUN}/paths/`;

const renderPaths = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={["/dashboard/develop/experiment/e1/paths"]}>
        <PathsView datasetId="d1" experimentId="e1" runIds={[RUN]} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const requestedUrls = () => http.get.mock.calls.map(([url]) => String(url));

// Let any request the page would send leave first.
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  vi.clearAllMocks();
});

describe("W6 Paths tab in a launch build", () => {
  it("shows one calm line, with no failed load, no Retry and no paths request", async () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    renderPaths();
    await settle();

    const line = screen.getByTestId("paths-not-in-release");
    expect(line).toHaveTextContent(/^Not available in this release$/);
    expect(line).toBeVisible();
    expect(screen.queryByText(/Couldn.t load this run.s paths/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
    expect(screen.queryByTestId("paths-loading")).toBeNull();
    // The tab itself stays, as a notice without dead toolbar controls.
    expect(screen.getByTestId("paths-view")).toBeInTheDocument();
    expect(screen.queryByTestId("paths-run")).toBeNull();
    expect(screen.queryByTestId("paths-compare")).toBeNull();
    // No request to the missing route.
    expect(requestedUrls().filter((url) => url.includes("/paths/"))).toEqual(
      [],
    );
  });
});

describe("W6 Paths tab outside a launch build", () => {
  it("still reads the run's paths (the prototype mock server has the route)", async () => {
    setLaunchOverrideForTest({
      launch: false,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    renderPaths();
    await waitFor(() => expect(requestedUrls()).toContain(PATHS_URL));
    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
  });
});
