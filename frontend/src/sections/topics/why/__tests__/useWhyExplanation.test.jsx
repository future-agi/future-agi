import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ contracted: true }));

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));
// Paths resolve through the real apiPath, which refuses one the generated
// contract does not list. Only the deliberate missing-path case is made up.
vi.mock("src/api/contracts/api-surface", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    apiPath: (template, params) => {
      if (state.contracted) return actual.apiPath(template, params);
      throw new Error(`API path is not in generated contract: ${template}`);
    },
  };
});

import axios from "src/utils/axios";
import { POLL_MS, useWhyExplanation } from "../whyApi";

const PATH = "/tracer/why/explanations/e1/";

function renderRead(id = "e1") {
  // No wait between retries, so a retried read settles quickly.
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useWhyExplanation(id), { wrapper });
}

beforeEach(() => {
  state.contracted = true;
  vi.mocked(axios.get).mockReset();
});

describe("useWhyExplanation", () => {
  it("fails the read, not the render, while the path is not contracted", async () => {
    state.contracted = false;
    const { result } = renderRead();
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error.message).toMatch(/not in generated contract/);
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("reads the explanation from the response's result", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { id: "e1", status: "completed" } },
    });
    const { result } = renderRead();
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ id: "e1", status: "completed" });
    expect(axios.get).toHaveBeenCalledWith(PATH, expect.anything());
  });

  it("does not retry a read refused with 404", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 404 });
    const { result } = renderRead();
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("retries a server fault twice before it fails", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 500 });
    const { result } = renderRead();
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("reads a running explanation again after the poll interval", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { id: "e1", status: "running" } },
    });
    renderRead();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2), {
      timeout: POLL_MS * 2,
    });
  });

  // The Reports badge and the Topics pill count a change once an explanation
  // names it, so a kept count is out of date when a run finishes.
  describe("the kept count of changes", () => {
    const COUNT = ["why", "changes-summary", "p1", "2026-12-22"];
    const read = (status) => ({
      data: { result: { id: "e1", project_id: "p1", status } },
    });
    const kept = () => {
      const client = new QueryClient();
      client.setQueryData(COUNT, { changes: 0 });
      client.setQueryData(["why", "changes-summary", "p2", "2026-12-22"], {});
      const wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      const { result } = renderHook(() => useWhyExplanation("e1"), { wrapper });
      const stale = (key) => client.getQueryState(key).isInvalidated;
      return { result, stale };
    };

    it("is read again once a run seen working completes", async () => {
      vi.mocked(axios.get)
        .mockResolvedValueOnce(read("running"))
        .mockResolvedValue(read("completed"));
      const { result, stale } = kept();
      await waitFor(() => expect(result.current.data?.status).toBe("running"));
      expect(stale(COUNT)).toBe(false);
      await waitFor(() => expect(stale(COUNT)).toBe(true), {
        timeout: POLL_MS * 2,
      });
      expect(stale(["why", "changes-summary", "p2", "2026-12-22"])).toBe(false);
    });

    it("stands when a finished explanation is opened", async () => {
      vi.mocked(axios.get).mockResolvedValue(read("completed"));
      const { result, stale } = kept();
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(stale(COUNT)).toBe(false);
    });
  });
});
