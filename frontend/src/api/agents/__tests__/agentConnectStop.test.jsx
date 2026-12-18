import { beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { useStopReplacedScan, useStopScan } from "../agentConnect";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    agentDefinitions: {
      scan: "/simulate/agents/scan/",
      scanDetail: (id) => `/simulate/agents/scan/${id}/`,
      scanStop: (id) => `/simulate/agents/scan/${id}/stop/`,
    },
  },
}));

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { client, Wrapper };
};

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

const renderReplaced = (scanId) => {
  const { client, Wrapper } = makeWrapper();
  const hook = renderHook(({ id }) => useStopReplacedScan(id), {
    wrapper: Wrapper,
    initialProps: { id: scanId },
  });
  return { client, ...hook };
};

const stopUrls = () => axios.post.mock.calls.map(([url]) => url);

beforeEach(() => {
  axios.post.mockReset();
  axios.post.mockResolvedValue({ data: { id: "x", status: "failed" } });
});

describe("useStopReplacedScan", () => {
  it("stops the old scan once another replaces it", async () => {
    const { rerender } = renderReplaced("scan-1");

    rerender({ id: "scan-2" });

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/agents/scan/scan-1/stop/",
      {},
    );
  });

  it("stops the old scan when the source is cleared", async () => {
    const { rerender } = renderReplaced("scan-1");

    rerender({ id: null });

    await waitFor(() =>
      expect(stopUrls()).toEqual(["/simulate/agents/scan/scan-1/stop/"]),
    );
  });

  it("does nothing for the first scan or the same scan again", async () => {
    const { rerender } = renderReplaced("scan-1");
    rerender({ id: "scan-1" });
    await settle();

    expect(axios.post).not.toHaveBeenCalled();
  });

  it("does nothing when a scan follows no scan", async () => {
    const { rerender } = renderReplaced(null);
    rerender({ id: "scan-1" });
    await settle();

    expect(axios.post).not.toHaveBeenCalled();
  });

  it("leaves a cached scan that already finished alone", async () => {
    const { client, rerender } = renderReplaced("scan-1");
    client.setQueryData(["agents", "scan", "scan-1"], { status: "completed" });

    rerender({ id: "scan-2" });
    await settle();
    expect(axios.post).not.toHaveBeenCalled();

    client.setQueryData(["agents", "scan", "scan-2"], { status: "running" });
    rerender({ id: "scan-3" });
    await waitFor(() =>
      expect(stopUrls()).toEqual(["/simulate/agents/scan/scan-2/stop/"]),
    );
  });

  it("does not stop the scan when the flow closes with it open", async () => {
    const { unmount } = renderReplaced("scan-1");

    unmount();
    await settle();

    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("useStopScan", () => {
  it("posts the stop for the scan given and nothing without one", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useStopScan(), { wrapper: Wrapper });

    act(() => result.current(undefined));
    act(() => result.current(null));
    await settle();
    expect(axios.post).not.toHaveBeenCalled();

    act(() => result.current("scan-9"));
    await waitFor(() =>
      expect(stopUrls()).toEqual(["/simulate/agents/scan/scan-9/stop/"]),
    );
  });

  it("keeps the same function across renders", () => {
    const { Wrapper } = makeWrapper();
    const { result, rerender } = renderHook(() => useStopScan(), {
      wrapper: Wrapper,
    });
    const first = result.current;

    rerender();

    expect(result.current).toBe(first);
  });
});
