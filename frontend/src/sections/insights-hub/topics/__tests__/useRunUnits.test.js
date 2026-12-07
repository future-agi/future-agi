import React from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ read: vi.fn() }));
const flag = vi.hoisted(() => ({ on: true }));

vi.mock("src/utils/axios", () => ({
  default: {},
  readQuery: (...args) => http.read(...args),
  endpoints: {
    project: { insightsRunUnits: (id) => `/runs/${id}/units` },
  },
}));

vi.mock("../../topicsExploreFlag", () => ({
  useTopicsExploreEnabled: () => flag.on,
}));

import { runUnitsKey, useRunUnits } from "../useRunUnits";

const TOTAL = 250;
const units = Array.from({ length: TOTAL }, (_, i) => ({ unit_id: `u${i}` }));

// The units endpoint, a page at a time.
const servePages = () =>
  http.read.mockImplementation((url, { params }) =>
    Promise.resolve({
      data: {
        status: true,
        result: {
          units: units.slice(params.offset, params.offset + params.limit),
          total: TOTAL,
        },
      },
    }),
  );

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
    expect(result.current.data).toHaveLength(TOTAL);
    expect(http.read.mock.calls.map(([, { params }]) => params)).toEqual([
      { offset: 0, limit: 200 },
      { offset: 200, limit: 200 },
    ]);
    expect(client.getQueryData(runUnitsKey("r1"))).toHaveLength(TOTAL);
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
