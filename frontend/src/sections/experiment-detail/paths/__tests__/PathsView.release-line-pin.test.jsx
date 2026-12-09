// The experiment Paths tab as the link serves it: a launch build with
// unreleased parts shown. Its route is absent, so the tab is one notice
// titled exactly "Not available in this release", with no toolbar, no failed
// load, no Retry and no paths request. This pins the line as it is.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";

// Every read stays pending: the test is about which requests are sent.
const http = vi.hoisted(() => ({
  get: vi.fn(() => new Promise(() => {})),
  post: vi.fn(() => new Promise(() => {})),
  absentPaths: false,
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
      http.absentPaths &&
      /^\/model-hub\/r4\/runs\/[^/]+\/paths\/?(?:\?|$)/.test(String(url))
        ? "/model-hub/r4/runs/{run_id}/paths/"
        : actual.absentTemplateOf(url, ...rest),
  };
});

import PathsView from "../PathsView";

const RUN = "run-a";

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
  http.absentPaths = false;
  vi.clearAllMocks();
});

describe("the Paths tab on the link", () => {
  it("reads the claimed backend-served run paths route in a default launch build", async () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
      showUnreleased: false,
    });
    renderPaths();
    await settle();

    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
    expect(screen.getByTestId("paths-view")).toBeInTheDocument();
    expect(screen.getByTestId("paths-run")).toBeInTheDocument();
    expect(requestedUrls()).toContain(`/model-hub/r4/runs/${RUN}/paths/`);
  });

  it('when the paths route is absent, says exactly "Not available in this release", with no toolbar and no paths request', async () => {
    http.absentPaths = true;
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
      showUnreleased: true,
    });
    renderPaths();
    await settle();

    const line = screen.getByTestId("paths-not-in-release");
    expect(line.textContent).toBe("Not available in this release");
    expect(line.closest("[role='alert']")).toBeNull();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
    expect(screen.getByTestId("paths-view")).toBeInTheDocument();
    expect(screen.queryByTestId("paths-run")).toBeNull();
    expect(screen.queryByTestId("paths-compare")).toBeNull();
    expect(requestedUrls().filter((url) => url.includes("/paths/"))).toEqual(
      [],
    );
  });
});
