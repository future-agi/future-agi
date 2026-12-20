import React from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ read: vi.fn() }));
const flag = vi.hoisted(() => ({ on: true }));

// The app's own endpoint list builds the URLs; only the reads are stubbed.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, readQuery: (...args) => http.read(...args) };
});

vi.mock("../../topicsExploreFlag", () => ({
  useTopicsExploreEnabled: () => flag.on,
}));

import { runUnitsKey, useRunUnits } from "../useRunUnits";

const TOTAL = 250;
const units = Array.from({ length: TOTAL }, (_, i) => ({ unit_id: `u${i}` }));
const otherUnits = [{ unit_id: "v0" }, { unit_id: "v1" }];

const R1_UNITS = "/tracer/insights/runs/r1/units/";
const R2_UNITS = "/tracer/insights/runs/r2/units/";
const served = { [R1_UNITS]: units, [R2_UNITS]: otherUnits };

// The units endpoints of runs r1 and r2, a page at a time. Any other read
// fails.
const servePages = () =>
  http.read.mockImplementation((url, { params }) => {
    const list = served[url];
    return list
      ? Promise.resolve({
          data: {
            status: true,
            result: {
              units: list.slice(params.offset, params.offset + params.limit),
              total: list.length,
            },
          },
        })
      : Promise.reject(new Error(`unexpected read ${url}`));
  });
const ids = (list) => (list ?? []).map((u) => u.unit_id);
const readsOf = (url) =>
  http.read.mock.calls
    .filter(([read]) => read === url)
    .map(([, { params }]) => params);

const wrapper = (client) => {
  const Wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};
const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

beforeEach(() => {
  http.read.mockReset();
  flag.on = true;
});

describe("useRunUnits", () => {
  it("reads every page of a run's units into one list", async () => {
    servePages();
    const client = newClient();
    const { result } = renderHook(() => useRunUnits("r1"), {
      wrapper: wrapper(client),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(ids(result.current.data)).toEqual(ids(units));
    expect(
      http.read.mock.calls.map(([url, { params }]) => [url, params]),
    ).toEqual([
      [R1_UNITS, { offset: 0, limit: 200 }],
      [R1_UNITS, { offset: 200, limit: 200 }],
    ]);
    expect(ids(client.getQueryData(runUnitsKey("r1")))).toEqual(ids(units));
  });

  it("keeps each run's units to itself", async () => {
    servePages();
    const client = newClient();
    const { result } = renderHook(
      () => ({ first: useRunUnits("r1"), second: useRunUnits("r2") }),
      { wrapper: wrapper(client) },
    );
    await waitFor(() => {
      expect(result.current.first.isSuccess).toBe(true);
      expect(result.current.second.isSuccess).toBe(true);
    });
    expect(ids(result.current.first.data)).toEqual(ids(units));
    expect(ids(result.current.second.data)).toEqual(ids(otherUnits));
    expect(readsOf(R1_UNITS)).toEqual([
      { offset: 0, limit: 200 },
      { offset: 200, limit: 200 },
    ]);
    expect(readsOf(R2_UNITS)).toEqual([{ offset: 0, limit: 200 }]);
    expect(http.read).toHaveBeenCalledTimes(3);
    expect(ids(client.getQueryData(runUnitsKey("r1")))).toEqual(ids(units));
    expect(ids(client.getQueryData(runUnitsKey("r2")))).toEqual(
      ids(otherUnits),
    );
  });

  it("keeps its list apart from the paged reads of the same run", () => {
    expect(runUnitsKey("r1")).toEqual(["insights", "units", "r1", "all"]);
  });

  it("reads nothing while the explore views are off", () => {
    flag.on = false;
    servePages();
    const { result } = renderHook(() => useRunUnits("r1"), {
      wrapper: wrapper(newClient()),
    });
    expect(result.current.fetchStatus).toBe("idle");
    expect(http.read).not.toHaveBeenCalled();
  });

  it("reads nothing without a run or when the caller holds it back", () => {
    servePages();
    renderHook(() => useRunUnits(null), { wrapper: wrapper(newClient()) });
    renderHook(() => useRunUnits("r1", { enabled: false }), {
      wrapper: wrapper(newClient()),
    });
    expect(http.read).not.toHaveBeenCalled();
  });
});
