import type { ReactNode } from "react";
import { createElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockAxios = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: mockAxios,
}));

import {
  EVIDENCE_REQUEST_TIMEOUT_MS,
  importedSourcesKey,
  useEvidenceImports,
} from "../evidenceImports";
import {
  importedDatasetRowsKey,
  useErrorFeedEvidenceSources,
  useErrorFeedIssueSituations,
  useFailingCaseEvidenceSources,
  useImportedDatasetRows,
  useImportedEvidenceSources,
} from "../evidenceSources";

const ENV_ID = "11111111-1111-1111-1111-111111111111";
const PROJECT_ID = "33333333-3333-3333-3333-333333333333";
const DATASET_ID = "44444444-4444-4444-4444-444444444444";

function createWrapper(retry: boolean | number = false) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry }, mutations: { retry: false } },
  });
  return function Wrapper({ children }: { children: ReactNode }) {
    return createElement(QueryClientProvider, { client }, children);
  };
}

function deferred<T = unknown>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  mockAxios.get.mockReset();
});

describe("evidence read hooks signal and timeout forwarding", () => {
  it("forwards AbortSignal and EVIDENCE_REQUEST_TIMEOUT_MS for failing cases", async () => {
    mockAxios.get.mockResolvedValueOnce({
      data: { runs: [], selected_run_id: "", cases: [] },
    });

    const { result } = renderHook(
      () => useFailingCaseEvidenceSources(ENV_ID, { runId: "exec-1" }),
      { wrapper: createWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockAxios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/failing-cases/`,
      {
        params: { run_id: "exec-1", limit: 20 },
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    );
  });

  it("forwards AbortSignal and EVIDENCE_REQUEST_TIMEOUT_MS for Error Feed issues, situations, and imported statuses", async () => {
    mockAxios.get.mockResolvedValue({ data: {} });

    const ef = renderHook(
      () =>
        useErrorFeedEvidenceSources(ENV_ID, {
          search: "refund",
          severity: "high",
        }),
      { wrapper: createWrapper() },
    );
    const sits = renderHook(
      () => useErrorFeedIssueSituations(ENV_ID, "ISS-482"),
      { wrapper: createWrapper() },
    );
    const imported = renderHook(
      () => useImportedEvidenceSources(ENV_ID, PROJECT_ID, ["s1", "s2"]),
      { wrapper: createWrapper() },
    );

    await waitFor(() => {
      expect(ef.result.current.isSuccess).toBe(true);
      expect(sits.result.current.isSuccess).toBe(true);
      expect(imported.result.current.isSuccess).toBe(true);
    });

    expect(mockAxios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/error-feed/`,
      {
        params: {
          search: "refund",
          severity: "high",
          status: "open",
          limit: 25,
          offset: 0,
        },
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    );
    expect(mockAxios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/error-feed/situations/`,
      {
        params: { cluster_id: "ISS-482" },
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    );
    expect(mockAxios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/imported/`,
      {
        params: { project_id: PROJECT_ID, ids: "s1,s2" },
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    );
  });

  it("asks for a dataset's held rows by dataset_id alone, and reads them again when an import write refreshes the imported sources", async () => {
    mockAxios.get.mockResolvedValueOnce({
      data: { statuses: { r1: "added" }, truncated: false, limit: 2000 },
    });
    // Read again after the write: more than the answer's limit, so cut short.
    mockAxios.get.mockResolvedValueOnce({
      data: { statuses: { r1: "added" }, truncated: true, limit: 2000 },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { result } = renderHook(
      () => useImportedDatasetRows(ENV_ID, DATASET_ID),
      {
        wrapper: ({ children }: { children: ReactNode }) =>
          createElement(QueryClientProvider, { client }, children),
      },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({
      statuses: { r1: "added" },
      truncated: false,
      limit: 2000,
    });
    expect(mockAxios.get).toHaveBeenCalledTimes(1);
    expect(mockAxios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/imported/`,
      {
        params: { dataset_id: DATASET_ID },
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    );

    expect(
      client.getQueryData(importedDatasetRowsKey(ENV_ID, DATASET_ID)),
    ).toEqual(result.current.data);

    // The key evidenceImports.js and evidenceReview.ts refresh after a write.
    await client.invalidateQueries({ queryKey: importedSourcesKey(ENV_ID) });
    await waitFor(() => expect(mockAxios.get).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(result.current.data).toEqual({
        statuses: { r1: "added" },
        truncated: true,
        limit: 2000,
      }),
    );
  });

  it("forwards AbortSignal and timeout for evidence-imports and disables implicit retries", async () => {
    mockAxios.get.mockRejectedValueOnce(new Error("timeout"));

    const { result } = renderHook(() => useEvidenceImports(ENV_ID), {
      wrapper: createWrapper(2),
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(mockAxios.get).toHaveBeenCalledTimes(1);
    expect(mockAxios.get).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/${ENV_ID}/evidence-imports/`,
      {
        signal: expect.any(AbortSignal),
        timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
      },
    );
  });

  it.each<[string, () => unknown, string]>([
    [
      "failing-cases",
      () => useFailingCaseEvidenceSources(ENV_ID),
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/failing-cases/`,
    ],
    [
      "error-feed",
      () => useErrorFeedEvidenceSources(ENV_ID),
      `/simulate/api/harness-environments/${ENV_ID}/evidence-sources/error-feed/`,
    ],
    [
      "evidence-imports",
      () => useEvidenceImports(ENV_ID),
      `/simulate/api/harness-environments/${ENV_ID}/evidence-imports/`,
    ],
  ])(
    "aborts pending %s request when unmounted",
    async (_label, useHook, expectedUrl) => {
      const pending = deferred();
      mockAxios.get.mockReturnValueOnce(pending.promise);

      const { unmount } = renderHook(useHook, { wrapper: createWrapper() });

      await waitFor(() => expect(mockAxios.get).toHaveBeenCalledTimes(1));
      const [url, config] = mockAxios.get.mock.calls[0] as [
        string,
        { signal: AbortSignal },
      ];
      expect(url).toBe(expectedUrl);
      expect(config.signal.aborted).toBe(false);

      unmount();
      expect(config.signal.aborted).toBe(true);
    },
  );

  it("aborts superseded failing-cases request when runId changes", async () => {
    const first = deferred();
    const second = deferred();
    mockAxios.get
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { rerender } = renderHook(
      ({ runId }: { runId: string }) =>
        useFailingCaseEvidenceSources(ENV_ID, { runId }),
      {
        initialProps: { runId: "exec-1" },
        wrapper: createWrapper(),
      },
    );

    await waitFor(() => expect(mockAxios.get).toHaveBeenCalledTimes(1));
    const firstSignal = (
      mockAxios.get.mock.calls[0][1] as { signal: AbortSignal }
    ).signal;
    expect(firstSignal.aborted).toBe(false);

    rerender({ runId: "exec-2" });

    await waitFor(() => expect(mockAxios.get).toHaveBeenCalledTimes(2));
    expect(firstSignal.aborted).toBe(true);
    const secondSignal = (
      mockAxios.get.mock.calls[1][1] as { signal: AbortSignal }
    ).signal;
    expect(secondSignal.aborted).toBe(false);
  });
});
