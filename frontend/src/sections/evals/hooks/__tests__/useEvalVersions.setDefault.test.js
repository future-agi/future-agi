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
  return { result, invalidate };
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

  it("reads nothing again when the server refuses", async () => {
    mocks.put.mockRejectedValue({ statusCode: 400, result: "Refused." });
    const { result, invalidate } = renderSetDefault();

    await act(async () => {
      await expect(result.current.mutateAsync("v1")).rejects.toBeTruthy();
    });

    expect(invalidate).not.toHaveBeenCalled();
  });
});
