import React from "react";
import PropTypes from "prop-types";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { useRunSourceCatalog, useVoiceSummary } from "../r4";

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

it("has entries for the served paths and voice-summary routes", () => {
  const r4 = endpoints.develop.r4;
  expect(r4.runPaths("r-1")).toBe("/model-hub/r4/runs/r-1/paths/");
  expect(r4.voiceSummary("d-1")).toBe(
    "/model-hub/r4/datasets/d-1/voice-summary/",
  );
  expect(r4.catalog).toBeUndefined();
});

it("reads the voice summary from the served route", async () => {
  get.mockResolvedValue({ data: { result: { voice: true, runs: [] } } });
  const { result } = renderHook(
    () => useVoiceSummary("d-1", { runIds: ["r-1", "r-2"] }),
    { wrapper: Wrapper },
  );
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get).toHaveBeenCalledWith(
    "/model-hub/r4/datasets/d-1/voice-summary/",
    {
      params: { runs: "r-1,r-2", baseline: undefined },
    },
  );
  expect(result.current.data).toEqual({ voice: true, runs: [] });
});

it("sends no request for the run-source catalog while it has no entry", async () => {
  const { result } = renderHook(() => useRunSourceCatalog(), {
    wrapper: Wrapper,
  });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(result.current.fetchStatus).toBe("idle");
  expect(get).not.toHaveBeenCalled();
});
