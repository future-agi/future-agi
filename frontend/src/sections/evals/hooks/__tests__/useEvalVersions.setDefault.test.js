import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { handleError } from "src/utils/queryErrorHandler";

const mocks = vi.hoisted(() => ({ put: vi.fn(), enqueueSnackbar: vi.fn() }));

vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
}));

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

function renderSetDefault(initialTemplateId = TEMPLATE_ID, clientOptions = {}) {
  const queryClient = new QueryClient({
    ...clientOptions,
    defaultOptions: {
      mutations: { retry: false },
      ...clientOptions.defaultOptions,
    },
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
  const { result, rerender } = renderHook(
    ({ id }) => useSetDefaultVersion(id),
    {
      initialProps: { id: initialTemplateId },
      wrapper: QueryWrapper,
    },
  );
  return { result, rerender, invalidate, queryClient };
}

const keysOf = (invalidate) =>
  invalidate.mock.calls.map(([filters]) => filters?.queryKey);

// A composite's version puts its evaluators back, so the composite's own
// detail (the form refills from it, under useCompositeDetail's key) and the
// evals list are read again, as useUpdateCompositeEval does.
describe("useSetDefaultVersion", () => {
  beforeEach(() => {
    mocks.put.mockReset();
    mocks.enqueueSnackbar.mockReset();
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

  it("updates and invalidates the originating template cache if templateId switches mid-flight", async () => {
    let resolvePut;
    mocks.put.mockReturnValue(
      new Promise((resolve) => {
        resolvePut = resolve;
      }),
    );
    const { result, rerender, invalidate, queryClient } =
      renderSetDefault("eval-a");
    queryClient.setQueryData(["evals", "versions", "eval-a"], {
      template_id: "eval-a",
      versions: [
        { id: "v2", version_number: 2, is_default: true, isDefault: true },
        { id: "v1", version_number: 1, is_default: false, isDefault: false },
      ],
      total: 2,
    });
    const evalBBefore = {
      template_id: "eval-b",
      versions: [
        { id: "v2", version_number: 2, is_default: true, isDefault: true },
        { id: "v1", version_number: 1, is_default: false, isDefault: false },
      ],
      total: 2,
    };
    queryClient.setQueryData(["evals", "versions", "eval-b"], evalBBefore);

    let pending;
    act(() => {
      pending = result.current.mutateAsync({
        templateId: "eval-a",
        versionId: "v1",
      });
    });
    rerender({ id: "eval-b" });

    await act(async () => {
      resolvePut({
        data: { result: { id: "v1", version_number: 1, is_default: true } },
      });
      await pending;
    });

    expect(mocks.put).toHaveBeenCalledWith(
      "/model-hub/eval-templates/eval-a/versions/v1/set-default/",
      {},
    );
    expect(
      queryClient.getQueryData(["evals", "versions", "eval-a"]).versions,
    ).toEqual([
      { id: "v2", version_number: 2, is_default: false, isDefault: false },
      { id: "v1", version_number: 1, is_default: true, isDefault: true },
    ]);
    expect(queryClient.getQueryData(["evals", "versions", "eval-b"])).toEqual(
      evalBBefore,
    );
    const invalidated = keysOf(invalidate);
    expect(invalidated).toEqual(
      expect.arrayContaining([
        ["evals", "versions", "eval-a"],
        ["evals", "detail", "eval-a"],
        ["evals", "composite", "eval-a"],
        ["evals", "list"],
      ]),
    );
    expect(invalidated).not.toContainEqual(["evals", "versions", "eval-b"]);
    expect(invalidated).not.toContainEqual(["evals", "detail", "eval-b"]);
    expect(invalidated).not.toContainEqual(["evals", "composite", "eval-b"]);
  });

  it("marks errors as handled so the global MutationCache handler does not emit a duplicate toast", async () => {
    mocks.put.mockRejectedValue({ statusCode: 400, result: "Refused." });
    const { result, queryClient } = renderSetDefault(TEMPLATE_ID, {
      mutationCache: new MutationCache({ onError: handleError }),
    });

    await act(async () => {
      await expect(
        result.current.mutateAsync({
          templateId: TEMPLATE_ID,
          versionId: "v1",
        }),
      ).rejects.toBeTruthy();
    });

    const mutation = queryClient.getMutationCache().getAll().at(-1);
    expect(mutation?.options.meta).toEqual({ errorHandled: true });
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });
});
