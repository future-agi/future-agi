import React from "react";
import PropTypes from "prop-types";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { useConnectMachines, useRunSourceCatalog } from "../r4";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { get, post: vi.fn() } };
});

let client;
function Wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Wrapper.propTypes = { children: PropTypes.node.isRequired };
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  get.mockReset();
});
afterEach(() => {
  cleanup();
  client.clear();
});

it("has entries for the served runner routes only", () => {
  const r4 = endpoints.develop.r4;
  expect(r4.connectMachines).toBe("/model-hub/r4/connect/machines/");
  expect(r4.runActivity("r-1")).toBe("/model-hub/r4/runs/r-1/activity/");
  expect(r4.runControl("r-1")).toBe("/model-hub/r4/runs/r-1/control/");
  expect(r4.catalog).toBeUndefined();
});

it("reads the machines from the served route", async () => {
  get.mockResolvedValue({
    data: {
      result: {
        results: [{ id: "m-1" }],
        offset: 0,
        limit: 50,
        has_more: false,
      },
    },
  });
  const { result } = renderHook(() => useConnectMachines(), {
    wrapper: Wrapper,
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get).toHaveBeenCalledWith("/model-hub/r4/connect/machines/");
  expect(result.current.data.results).toEqual([{ id: "m-1" }]);
});

it("sends no request for the run-source catalog while it has no entry", async () => {
  const { result } = renderHook(() => useRunSourceCatalog(), {
    wrapper: Wrapper,
  });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(result.current.fetchStatus).toBe("idle");
  expect(get).not.toHaveBeenCalled();
});
