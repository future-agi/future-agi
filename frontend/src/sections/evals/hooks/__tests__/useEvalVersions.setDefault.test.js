import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({ put: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    develop: {
      eval: {
        setDefaultVersion: (templateId, versionId) =>
          `/model-hub/eval-templates/${templateId}/versions/${versionId}/set-default/`,
      },
    },
  },
}));

import { useSetDefaultVersion } from "../useEvalVersions";

const TEMPLATE_ID = "composite-1";

function renderSetDefault() {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  function QueryWrapper({ children }) {
    return React.createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  const { result } = renderHook(() => useSetDefaultVersion(TEMPLATE_ID), {
    wrapper: QueryWrapper,
  });
  return { result, invalidate, queryClient };
}

const keysOf = (invalidate) =>
  invalidate.mock.calls.map(([filters]) => filters?.queryKey);

// A composite's version puts its evaluators back, so the composite's own
// detail (the form refills from it, under useCompositeDetail's key) and the
// evals list are read again, as useUpdateCompositeEval does.
describe("useSetDefaultVersion", () => {
  beforeEach(() => {
    mocks.put.mockReset();
  });

  it("reads the versions, the detail, the composite's detail and the list again on success", async () => {
    mocks.put.mockResolvedValue({
      data: { result: { id: "v1", version_number: 1, is_default: true } },
    });
    const { result, invalidate } = renderSetDefault();

    await act(async () => {
      await result.current.mutateAsync("v1");
    });

    expect(mocks.put).toHaveBeenCalledWith(
      `/model-hub/eval-templates/${TEMPLATE_ID}/versions/v1/set-default/`,
      {},
    );
    expect(keysOf(invalidate)).toEqual(
      expect.arrayContaining([
        ["evals", "versions", TEMPLATE_ID],
        ["evals", "detail", TEMPLATE_ID],
        ["evals", "composite", TEMPLATE_ID],
        ["evals", "list"],
      ]),
    );
  });

  it("updates cached versions synchronously on success before invalidating", async () => {
    mocks.put.mockResolvedValue({
      data: { result: { id: "v1", version_number: 1, is_default: true } },
    });
    const { result, invalidate, queryClient } = renderSetDefault();
    queryClient.setQueryData(["evals", "versions", TEMPLATE_ID], {
      template_id: TEMPLATE_ID,
      versions: [
        { id: "v2", version_number: 2, is_default: true, isDefault: true },
        { id: "v1", version_number: 1, is_default: false, isDefault: false },
      ],
      total: 2,
    });

    await act(async () => {
      await result.current.mutateAsync("v1");
    });

    const cached = queryClient.getQueryData(["evals", "versions", TEMPLATE_ID]);
    expect(cached.versions).toEqual([
      { id: "v2", version_number: 2, is_default: false, isDefault: false },
      { id: "v1", version_number: 1, is_default: true, isDefault: true },
    ]);
    expect(keysOf(invalidate)).toEqual(
      expect.arrayContaining([
        ["evals", "versions", TEMPLATE_ID],
        ["evals", "detail", TEMPLATE_ID],
        ["evals", "composite", TEMPLATE_ID],
        ["evals", "list"],
      ]),
    );
  });

  it("leaves cached versions untouched if the cache does not contain the activated versionId", async () => {
    mocks.put.mockResolvedValue({
      data: { result: { id: "v1", version_number: 1, is_default: true } },
    });
    const { result, queryClient } = renderSetDefault();
    const unrelated = {
      template_id: "other-eval",
      versions: [{ id: "other-v1", version_number: 1, is_default: true }],
      total: 1,
    };
    queryClient.setQueryData(["evals", "versions", TEMPLATE_ID], unrelated);

    await act(async () => {
      await result.current.mutateAsync("v1");
    });

    expect(queryClient.getQueryData(["evals", "versions", TEMPLATE_ID])).toBe(
      unrelated,
    );
  });

  it("reads nothing again and leaves cached versions intact when the server refuses", async () => {
    mocks.put.mockRejectedValue({ statusCode: 400, result: "Refused." });
    const { result, invalidate, queryClient } = renderSetDefault();
    const before = {
      template_id: TEMPLATE_ID,
      versions: [
        { id: "v2", version_number: 2, is_default: true },
        { id: "v1", version_number: 1, is_default: false },
      ],
      total: 2,
    };
    queryClient.setQueryData(["evals", "versions", TEMPLATE_ID], before);

    await act(async () => {
      await expect(result.current.mutateAsync("v1")).rejects.toBeTruthy();
    });

    expect(invalidate).not.toHaveBeenCalled();
    expect(
      queryClient.getQueryData(["evals", "versions", TEMPLATE_ID]),
    ).toEqual(before);
  });
});
