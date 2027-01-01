import { beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const {
  sourceSummaryKey,
  useAcceptSource,
  useEnvironmentSourceReview,
  useEnvironmentSources,
  usePrepareKbSource,
  usePrepareUploadSource,
} = await import("../sourceImports");

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  axios.get.mockReset();
  axios.post.mockReset();
});

describe("Environment source API", () => {
  it("reads the safe summary for one Environment", async () => {
    axios.get.mockResolvedValueOnce({ data: { sources: [] } });
    const { result } = renderHook(() => useEnvironmentSources("env-1"), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/sources/",
      { signal: expect.any(AbortSignal) },
    );
  });

  it("prepares an authorized Knowledge Base selection", async () => {
    axios.post.mockResolvedValueOnce({ data: { import_ref: "signed" } });
    const { result } = renderHook(() => usePrepareKbSource("env-1"), {
      wrapper,
    });
    const body = {
      selection: {
        kind: "knowledge_base",
        kb_id: "kb-1",
        whole_collection: true,
      },
    };

    await act(() => result.current.mutateAsync(body));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/sources/imports/prepare/",
      body,
    );
  });

  it("sends uploads as multipart data with the prepared draft basis", async () => {
    axios.post.mockResolvedValueOnce({ data: { import_ref: "signed" } });
    const { result } = renderHook(() => usePrepareUploadSource("env-1"), {
      wrapper,
    });
    const file = new File(["id,name\n1,Asha"], "customers.csv", {
      type: "text/csv",
    });

    await act(() =>
      result.current.mutateAsync({
        files: [file],
        purpose: "seed_records",
        versionId: "version-1",
        draft: { id: "draft-1", revision: 4 },
      }),
    );
    const [, body] = axios.post.mock.calls[0];
    expect(axios.post.mock.calls[0][0]).toBe(
      "/simulate/api/harness-environments/env-1/sources/uploads/prepare/",
    );
    expect(body.getAll("files")).toEqual([file]);
    expect(body.get("purpose")).toBe("seed_records");
    expect(body.get("expected_environment_version_id")).toBe("version-1");
    expect(body.get("expected_draft_id")).toBe("draft-1");
    expect(body.get("expected_draft_revision")).toBe("4");
  });

  it("accepts the signed review into the draft", async () => {
    axios.post.mockResolvedValueOnce({ data: { draft: { revision: 1 } } });
    const { result } = renderHook(() => useAcceptSource("env-1"), { wrapper });
    const body = { import_ref: "signed", review: { reference_reviews: [] } };

    await act(() => result.current.mutateAsync(body));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/sources/imports/accept/",
      body,
    );
  });

  it("surfaces a stale signed review and invalidates the stored server basis", async () => {
    const error = { statusCode: 409, code: "source_import_stale" };
    axios.post.mockRejectedValueOnce(error);
    client.setQueryData(sourceSummaryKey("env-1"), {
      draft: true,
      sources: [],
    });
    const { result } = renderHook(() => useAcceptSource("env-1"), { wrapper });

    await act(async () => {
      await expect(
        result.current.mutateAsync({ import_ref: "stale" }),
      ).rejects.toEqual(error);
    });
    expect(client.getQueryState(sourceSummaryKey("env-1")).isInvalidated).toBe(
      true,
    );
  });

  it("shows an acceptance the server gives back only when it is read, with the live socket connected", async () => {
    const REVIEW = "0d4c7a9e-1b2f-4c3d-8e5f-6a7b8c9d0e1f";
    const digest = `sha256:${"ab".repeat(32)}`;
    // simulate/services/harness_source_reviews.py public_review, for an
    // environment's review.
    const review = (state, acceptanceError) => ({
      id: REVIEW,
      state,
      revision: 2,
      scope: {
        kind: "environment",
        id: "1e5d8b0f-2c3a-4d4e-9f60-7b8c9d0e1f20",
        environment_version_id: "2f6e9c1a-3d4b-4e5f-8a71-8c9d0e1f2a3b",
        draft: null,
        suite_version_id: "3a7f0d2b-4e5c-4f60-9b82-9d0e1f2a3b4c",
        suite_draft: null,
        target_table: "customers",
        schema_digest: digest,
      },
      draft_digest: digest,
      preview: { sources: [], diagnostics: [] },
      receipt: null,
      expires_at: "2026-12-21T10:00:00Z",
      acceptance_error: acceptanceError,
    });
    vi.useFakeTimers();
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    try {
      axios.get
        .mockResolvedValueOnce({ data: review("accepting", null) })
        .mockResolvedValue({
          data: review("ready", "source_acceptance_timed_out"),
        });
      const { result, unmount } = renderHook(
        () => useEnvironmentSourceReview(REVIEW),
        { wrapper },
      );
      await act(() => vi.advanceTimersByTimeAsync(100));
      expect(result.current.data.state).toBe("accepting");

      await act(() => vi.advanceTimersByTimeAsync(5000));
      expect(result.current.data.state).toBe("ready");
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(axios.get).toHaveBeenCalledTimes(2);
      unmount();
    } finally {
      socket.mockRestore();
      vi.useRealTimers();
    }
  });
});
