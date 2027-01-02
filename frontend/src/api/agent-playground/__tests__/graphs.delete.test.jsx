import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PropTypes from "prop-types";

import axios, { endpoints } from "src/utils/axios";
import { useDeleteGraphs } from "../graphs";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn(),
    },
  };
});

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("useDeleteGraphs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.post.mockResolvedValue({ data: { status: true } });
  });

  it("forwards trimmed search query param on select-all bulk delete", async () => {
    const { result } = renderHook(() => useDeleteGraphs(), {
      wrapper: makeWrapper(),
    });

    await act(async () => {
      await result.current.mutateAsync({
        selectAll: true,
        excludeIds: ["graph-1"],
        search: "  billing  ",
      });
    });

    expect(axios.post).toHaveBeenCalledWith(
      endpoints.agentPlayground.deleteGraphs,
      { select_all: true, exclude_ids: ["graph-1"] },
      { params: { search: "billing" } },
    );
  });

  it("omits search query param when search is blank or when deleting explicit ids", async () => {
    const { result } = renderHook(() => useDeleteGraphs(), {
      wrapper: makeWrapper(),
    });

    await act(async () => {
      await result.current.mutateAsync({
        selectAll: true,
        excludeIds: [],
        search: "   ",
      });
    });
    expect(axios.post).toHaveBeenLastCalledWith(
      endpoints.agentPlayground.deleteGraphs,
      { select_all: true, exclude_ids: [] },
    );

    await act(async () => {
      await result.current.mutateAsync({
        selectAll: false,
        ids: ["graph-2"],
        search: "billing",
      });
    });
    expect(axios.post).toHaveBeenLastCalledWith(
      endpoints.agentPlayground.deleteGraphs,
      { select_all: false, ids: ["graph-2"] },
    );
  });
});
