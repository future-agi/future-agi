import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    develop: {
      eval: {
        listEvalTemplates: "/evals/list/",
        listEvalTemplateCharts: "/evals/list-charts/",
      },
    },
  },
}));

import {
  postEvalsList,
  useEvalsList,
  useEvalsListCharts,
} from "../useEvalsList";

function createQueryWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function QueryWrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
}

const chart = {
  "eval-1": {
    chart: [{ timestamp: "2026-08-11T00:00:00", value: 7 }],
    error_rate: [{ timestamp: "2026-08-11T00:00:00", value: 2 }],
    run_count: 7,
  },
};

describe("the evals list against a v1.68.0 server", () => {
  beforeEach(() => mocks.post.mockReset());
  // utils/axios rejects with the response body and its status.
  const refused = { statusCode: 400, message: '"dag" is not a valid choice.' };
  const rows = { data: { result: { items: [{ id: "eval-1" }], total: 1 } } };

  it("asks again for the types that server knows when it refuses 'dag'", async () => {
    mocks.post.mockRejectedValueOnce(refused).mockResolvedValueOnce(rows);
    const { result } = renderHook(
      () =>
        useEvalsList({
          search: "tone",
          filters: { output_type: ["pass_fail"], eval_type_not: ["dag"] },
        }),
      { wrapper: createQueryWrapper() },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.items).toEqual([{ id: "eval-1" }]);
    expect(mocks.post).toHaveBeenCalledTimes(2);
    // Never without a type: v1.68.0 also refuses a page that holds a tree.
    expect(mocks.post).toHaveBeenLastCalledWith("/evals/list/", {
      page: 0,
      page_size: 25,
      search: "tone",
      owner_filter: "all",
      filters: {
        output_type: ["pass_fail"],
        eval_type: ["llm", "code", "agent"],
      },
      sort_by: "updated_at",
      sort_order: "desc",
    });
  });

  it("keeps the type the user picked", async () => {
    mocks.post.mockRejectedValueOnce(refused).mockResolvedValueOnce(rows);
    await postEvalsList({
      filters: { eval_type: ["code", "remote"], eval_type_not: ["dag"] },
    });
    expect(mocks.post).toHaveBeenLastCalledWith("/evals/list/", {
      filters: { eval_type: ["code"] },
    });
  });

  it.each([
    ["another failure", { statusCode: 500 }, { eval_type_not: ["dag"] }],
    ["a list that leaves no trees out", refused, null],
    [
      "a type that server does not know",
      refused,
      { eval_type: ["remote"], eval_type_not: ["dag"] },
    ],
  ])("does not ask again after %s", async (_, error, filters) => {
    mocks.post.mockRejectedValueOnce(error);
    await expect(postEvalsList({ filters })).rejects.toBe(error);
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });
});

describe("useEvalsListCharts bounded-read contract", () => {
  beforeEach(() => vi.clearAllMocks());

  it("keeps exactness metadata with an exact chart", async () => {
    mocks.post.mockResolvedValue({
      data: {
        result: {
          charts: chart,
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          data_stale: false,
        },
      },
    });
    const { result } = renderHook(() => useEvalsListCharts(["eval-1"]), {
      wrapper: createQueryWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toMatchObject({
      charts: chart,
      query_complete: true,
      query_status: "complete",
      query_sampled: false,
      data_stale: false,
    });
  });

  it("keeps cached stale charts and their visible stale marker", async () => {
    mocks.post.mockResolvedValue({
      data: {
        result: {
          charts: chart,
          query_complete: false,
          query_status: "stale",
          query_sampled: false,
          query_error_code: "read_budget_exceeded",
          data_stale: true,
        },
      },
    });
    const { result } = renderHook(() => useEvalsListCharts(["eval-1"]), {
      wrapper: createQueryWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.charts).toEqual(chart);
    expect(result.current.data).toMatchObject({
      query_complete: false,
      query_status: "stale",
      query_error_code: "read_budget_exceeded",
      data_stale: true,
    });
  });

  it("does not expose a degraded zero-filled payload as real chart data", async () => {
    mocks.post.mockResolvedValue({
      data: {
        result: {
          charts: chart,
          query_complete: false,
          query_status: "degraded",
          query_sampled: false,
          query_error_code: "read_budget_exceeded",
          data_stale: false,
        },
      },
    });
    const { result } = renderHook(() => useEvalsListCharts(["eval-1"]), {
      wrapper: createQueryWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.charts).toEqual({});
    expect(result.current.data).toMatchObject({
      query_complete: false,
      query_status: "degraded",
      query_error_code: "read_budget_exceeded",
    });
  });

  it("fails a metadata-less 2xx body closed", async () => {
    mocks.post.mockResolvedValue({ data: { result: { charts: chart } } });
    const { result } = renderHook(() => useEvalsListCharts(["eval-1"]), {
      wrapper: createQueryWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.charts).toEqual({});
  });
});
