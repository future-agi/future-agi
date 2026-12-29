import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const postMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { post: postMock },
  endpoints: {
    develop: {
      versions: {
        list: (datasetId) => `/model-hub/datasets/${datasetId}/versions/`,
      },
    },
  },
}));

const { useSaveDatasetVersion } = await import("../dataset-versions");

function wrapper({ children }) {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

afterEach(() => {
  postMock.mockReset();
});

describe("useSaveDatasetVersion 409 disambiguation", () => {
  it("does not misclassify 409 dataset_versioning_off as a stale-base version conflict", async () => {
    postMock.mockRejectedValueOnce({
      statusCode: 409,
      code: "dataset_versioning_off",
      message: "Dataset versioning is switched off.",
    });

    const { result } = renderHook(() => useSaveDatasetVersion("ds-1"), {
      wrapper,
    });

    let caught;
    try {
      await result.current.mutateAsync({ items: [] });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeTruthy();
    expect(caught.isVersionConflict).not.toBe(true);
    expect(caught.isVersioningOff).toBe(true);
    expect(caught.code).toBe("dataset_versioning_off");
    expect(caught.message).toBe("Dataset versioning is switched off.");
  });

  it("still classifies an ordinary 409 as isVersionConflict", async () => {
    postMock.mockRejectedValueOnce({
      statusCode: 409,
      result: "dataset_version_conflict",
    });

    const { result } = renderHook(() => useSaveDatasetVersion("ds-1"), {
      wrapper,
    });

    let caught;
    try {
      await result.current.mutateAsync({ items: [] });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeTruthy();
    expect(caught.isVersionConflict).toBe(true);
    expect(caught.isVersioningOff).not.toBe(true);
  });
});
