import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({ contracted: true }));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
// The real apiPath refuses a path the generated contract does not list;
// `contracted` switches between that refusal and a resolved path. The list
// and start paths reach the contract with the backend change, so until then
// the page must fail the read, not the render.
vi.mock("src/api/contracts/api-surface", async (importOriginal) => ({
  ...(await importOriginal()),
  apiPath: (template) => {
    if (!state.contracted) {
      throw new Error(`API path is not in generated contract: ${template}`);
    }
    return template;
  },
}));

import axios from "src/utils/axios";
import { startExplanation, useWhyExplanations } from "../whyList";

const PATH = "/tracer/why/explanations/";

function renderList(projectId = "p1", options) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useWhyExplanations(projectId, options), { wrapper });
}

beforeEach(() => {
  state.contracted = true;
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
});

describe("useWhyExplanations", () => {
  it("fails the read, not the render, while the path is not contracted", async () => {
    state.contracted = false;
    const { result } = renderList();
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error.message).toMatch(/not in generated contract/);
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("reads the project's explanations from the response's result", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { explanations: [{ id: "e1", status: "completed" }] } },
    });
    const { result } = renderList();
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([{ id: "e1", status: "completed" }]);
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      params: { project_id: "p1" },
      signal: expect.anything(),
    });
  });

  it.each([
    ["no result", { data: {} }],
    ["a result without a list", { data: { result: { explanations: null } } }],
    ["no response", undefined],
  ])("reads an empty list from %s", async (_label, response) => {
    vi.mocked(axios.get).mockResolvedValue(response);
    const { result } = renderList();
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([]);
  });

  it("does not read without a project, or while turned off", () => {
    renderList(null);
    renderList("p1", { enabled: false });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("does not retry a read refused with 403", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 403 });
    const { result } = renderList();
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("has the count of changes read again once a run in the list completes", async () => {
    const count = ["why", "changes-summary", "p1", "2026-12-22"];
    const client = new QueryClient();
    client.setQueryData(count, { changes: 0 });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const answer = (status) => ({
      data: {
        result: {
          explanations: [
            { id: "e2", status },
            { id: "e1", status: "completed" },
          ],
        },
      },
    });
    vi.mocked(axios.get).mockResolvedValue(answer("running"));
    const { result } = renderHook(() => useWhyExplanations("p1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // The run already finished when the list was opened changes nothing.
    expect(client.getQueryState(count).isInvalidated).toBe(false);
    vi.mocked(axios.get).mockResolvedValue(answer("completed"));
    await act(() => result.current.refetch());
    await waitFor(() =>
      expect(client.getQueryState(count).isInvalidated).toBe(true),
    );
  });
});

describe("startExplanation", () => {
  const body = { project_id: "p1" };

  it("posts the body and returns the new explanation", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e9", status: "pending" } },
    });
    await expect(startExplanation(body)).resolves.toEqual({
      id: "e9",
      status: "pending",
    });
    expect(axios.post).toHaveBeenCalledWith(PATH, body);
  });

  it("returns null when no id came back", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { result: {} } });
    await expect(startExplanation(body)).resolves.toBeNull();
  });

  it("rejects, rather than throwing, while the path is not contracted", async () => {
    state.contracted = false;
    const started = startExplanation(body);
    expect(started).toBeInstanceOf(Promise);
    await expect(started).rejects.toThrow(/not in generated contract/);
    expect(axios.post).not.toHaveBeenCalled();
  });
});
