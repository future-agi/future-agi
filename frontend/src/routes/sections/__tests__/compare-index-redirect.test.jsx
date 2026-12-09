// OME-939: the compare index route (`/dashboard/develop/:dataset/compare`)
// must follow the same opening-tab rule as Compare links (compareOpeningTab):
// open Summary when Matrix or Data cannot line the runs up, keep Matrix or
// Data when they do, keep Data for filters/review, and keep legacy redirects
// on Data without reading dataset runs.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Outlet, useLocation, useRoutes } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { dashboardRoutes } from "../dashboard";

const DATASET = "241c0000-0000-4000-8000-000000000010";
const RUNS_URL = `/model-hub/datasets/${DATASET}/runs/`;
const LEGACY_A = "legacy:241c0000-0000-4000-8000-000000000030";
const LEGACY_B = "legacy:241c0000-0000-4000-8000-000000000031";

const makeRun = (n, group, extra = {}) => ({
  run_id: `241c0000-0000-4000-8000-00000000000${n}`,
  label: `#${n}`,
  name: `Run ${n}`,
  status: "Completed",
  listed: true,
  created_at: `2026-11-2${n}T10:00:00Z`,
  ...(group === undefined ? {} : { comparison_group: group }),
  dataset_version: { id: "snapshot", number: 1 },
  trials: 1,
  ...extra,
});

// #1 uses two evaluators; #3, #4 and #5 share three evaluators.
const R1 = makeRun(1, "two-evals");
const R3 = makeRun(3, "three-evals");
const R4 = makeRun(4, "three-evals");
const R5 = makeRun(5, "three-evals");

const [{ children: dashboardChildren }] = dashboardRoutes(null, null, {
  omega: { enabled: false, pending: false },
});
const compareRoute = dashboardChildren
  .find(({ path }) => path === "develop")
  .children.find(({ path }) => path === ":dataset/compare");

function CompareOutletHost() {
  const { pathname, search } = useLocation();
  return (
    <>
      <output data-testid="location">{`${pathname}${search}`}</output>
      <Outlet />
    </>
  );
}

const routes = [
  {
    ...compareRoute,
    path: "/dashboard/develop/:dataset/compare",
    element: <CompareOutletHost />,
  },
];

function RouterProbe() {
  return useRoutes(routes);
}

const catalogReply = (results, extra = {}) => ({
  data: {
    status: true,
    result: {
      results,
      count: results.length,
      offset: 0,
      has_more: false,
      pinned_run_id: null,
      ...extra,
    },
  },
});

const compareIndex = (params) => {
  const search = new URLSearchParams(params).toString();
  return `/dashboard/develop/${DATASET}/compare${search ? `?${search}` : ""}`;
};

let client;
let getSpy;

// The native redirect is a lazy route chunk; load it once up front so the
// first test's waitFor does not also pay for transforming its imports.
beforeAll(async () => {
  await import("../NativeCompareIndexRedirect");
});

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  getSpy = vi.spyOn(axios, "get");
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
});

function mountIndex(entry, catalogRuns = [R1, R3, R4, R5]) {
  getSpy.mockImplementation(async (url) => {
    if (url === RUNS_URL) return catalogReply(catalogRuns);
    return catalogReply([]);
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[entry]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <RouterProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const currentLocation = () => screen.getByTestId("location").textContent;

describe("CompareIndexRedirect", () => {
  it("opens Summary when the baseline run cannot line up with the other runs for Matrix", async () => {
    const query = `runs=${R1.run_id},${R4.run_id},${R3.run_id}&baseline=${R1.run_id}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/summary?${query}`,
      ),
    );
  });

  it("opens Summary when no two selected runs share a comparison group", async () => {
    const soloRuns = [
      makeRun(5, null),
      makeRun(6, null),
      makeRun(7, null),
    ];
    const query = `runs=${soloRuns.map((r) => r.run_id).join(",")}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`, soloRuns);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/summary?${query}`,
      ),
    );
  });

  it("opens Summary for two runs of different kinds whose comparison groups differ", async () => {
    const promptRun = makeRun(1, "group-a", { config: { kind: "prompt" } });
    const agentRun = makeRun(2, "group-b", { config: { kind: "agent" } });
    const query = `runs=${promptRun.run_id},${agentRun.run_id}&baseline=${promptRun.run_id}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`, [
      promptRun,
      agentRun,
    ]);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/summary?${query}`,
      ),
    );
  });

  it("opens Summary for two runs of one kind whose comparison groups differ", async () => {
    const query = `runs=${R1.run_id},${R3.run_id}&baseline=${R1.run_id}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/summary?${query}`,
      ),
    );
  });

  it("keeps Matrix when at least two runs line up with the baseline", async () => {
    const query = `runs=${R1.run_id},${R4.run_id},${R3.run_id}&baseline=${R3.run_id}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/matrix?${query}`,
      ),
    );
  });

  it("keeps Matrix when comparison groups are absent on the run records", async () => {
    const unnamed = [
      makeRun(1, undefined),
      makeRun(2, undefined),
      makeRun(3, undefined),
    ];
    const query = `runs=${unnamed.map((r) => r.run_id).join(",")}&baseline=${unnamed[0].run_id}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`, unnamed);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/matrix?${query}`,
      ),
    );
  });

  it("keeps Data when two runs of one kind share a comparison group", async () => {
    const query = `runs=${R3.run_id},${R4.run_id}&baseline=${R3.run_id}`;
    mountIndex(`/dashboard/develop/${DATASET}/compare?${query}`);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/data?${query}`,
      ),
    );
  });

  it("keeps Data when a review or filter query is requested", async () => {
    const entry = compareIndex({
      runs: `${R1.run_id},${R4.run_id},${R3.run_id}`,
      baseline: R1.run_id,
      review: "pairwise",
    });
    const search = entry.slice(entry.indexOf("?"));
    mountIndex(entry);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/data${search}`,
      ),
    );
  });

  it("redirects legacy compare links to Data without reading dataset runs", async () => {
    const entry = compareIndex({
      runs: `${LEGACY_A},${LEGACY_B}`,
      baseline: LEGACY_A,
    });
    const search = entry.slice(entry.indexOf("?"));
    mountIndex(entry);
    await waitFor(() =>
      expect(currentLocation()).toBe(
        `/dashboard/develop/${DATASET}/compare/data${search}`,
      ),
    );
    expect(getSpy).not.toHaveBeenCalled();
  });
});
