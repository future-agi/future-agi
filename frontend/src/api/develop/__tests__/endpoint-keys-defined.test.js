import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import React from "react";

const http = vi.hoisted(() => ({
  get: vi.fn(() => Promise.resolve({ data: { result: [] } })),
  post: vi.fn(() => Promise.resolve({ data: {} })),
  put: vi.fn(() => Promise.resolve({ data: {} })),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: http };
});

import { endpoints } from "src/utils/axios";
import {
  fetchAllAudit,
  useDatasetAccessQuery,
  useSharingPolicyQuery,
  useUpdateDatasetAccess,
} from "../dataset-access";

const DATASET = "0f6c9b8e-6a0e-4b8f-9d6c-2d3c1b0a9e11";
const WORKSPACE = "6f1d2c3b-4a5e-4f60-8a9b-0c1d2e3f4a5b";
const EXPERIMENT = "a960d98a-1f39-4409-ae70-476b3f8eae37";

const wrapper = ({ children }) =>
  React.createElement(
    QueryClientProvider,
    {
      client: new QueryClient({
        defaultOptions: { queries: { retry: false } },
      }),
    },
    children,
  );

describe("experiment endpoints the create form and baseline chips call", () => {
  it("defines carryOverPreview on the generated surface", () => {
    expect(endpoints.develop.experiment.carryOverPreview()).toBe(
      "/model-hub/experiments/v2/carry-over-preview/",
    );
  });

  it("defines ciSummary for one experiment", () => {
    expect(endpoints.develop.experiment.ciSummary(EXPERIMENT)).toBe(
      `/model-hub/experiments/v2/${EXPERIMENT}/ci-summary/`,
    );
  });
});

describe("dataset access hooks read the w4 endpoints", () => {
  it("fetches the dataset's access record", async () => {
    http.get.mockClear();
    const { result } = renderHook(() => useDatasetAccessQuery(DATASET), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(http.get).toHaveBeenCalledWith(
      `/model-hub/datasets/${DATASET}/access/`,
    );
  });

  it("fetches the workspace sharing policy", async () => {
    http.get.mockClear();
    const { result } = renderHook(() => useSharingPolicyQuery(WORKSPACE), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(http.get).toHaveBeenCalledWith(
      `/model-hub/workspaces/${WORKSPACE}/sharing-policy/`,
    );
  });

  it("updates access instead of rejecting as not configured", async () => {
    http.put.mockClear();
    const { result } = renderHook(() => useUpdateDatasetAccess(DATASET), {
      wrapper,
    });
    await result.current.mutateAsync({ members: [] });
    expect(http.put.mock.calls[0][0]).toBe(
      `/model-hub/datasets/${DATASET}/access/`,
    );
  });

  it("pages the audit log from the audit endpoint", async () => {
    http.get.mockClear();
    http.get.mockResolvedValueOnce({
      data: { entries: [], total: 0, next_cursor: null },
    });
    await fetchAllAudit({ dataset_id: DATASET }, { maxPages: 1 });
    expect(http.get.mock.calls[0][0]).toBe("/model-hub/audit/");
  });
});
