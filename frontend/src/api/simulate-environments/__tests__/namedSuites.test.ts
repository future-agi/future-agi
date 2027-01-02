import type { ReactNode } from "react";
import { createElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockAxios = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: mockAxios,
}));

import {
  behindLatestKeysOf,
  createNamedSuite,
  deleteNamedSuite,
  listNamedSuites,
  namedSuiteErrorMessage,
  namedSuitesKey,
  updateNamedSuite,
  useCreateNamedSuite,
  useDeleteNamedSuite,
  useNamedSuites,
  useUpdateNamedSuite,
  type NamedSuite,
} from "../namedSuites";
import { harnessScenariosListKey } from "../scenariosHooks";

const SAMPLE_SUITE: NamedSuite = {
  id: "suite-1",
  name: "Refund release gate",
  description: "Must pass before deploy",
  version: 3,
  scenario_keys: ["scn-1", "scn-2"],
  revs: {
    "scn-1": {
      revision: 2,
      digest: "sha256:aaa",
      suite_version_id: "sv-1",
      behind_latest: false,
    },
    "scn-2": {
      revision: 1,
      digest: "sha256:bbb",
      suite_version_id: "sv-1",
      behind_latest: true,
    },
  },
  updated_at: "2026-12-03T10:00:00Z",
};

function createWrapper(client: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return createElement(QueryClientProvider, { client }, children);
  };
}

describe("namedSuites API contract", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("lists named suites from the B2.1 collection endpoint", async () => {
    mockAxios.get.mockResolvedValueOnce({ data: { suites: [SAMPLE_SUITE] } });

    const suites = await listNamedSuites("env-1");

    expect(mockAxios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/named-suites/",
      { signal: undefined },
    );
    expect(suites).toEqual([SAMPLE_SUITE]);
  });

  it("creates a named suite with POST and returns the created item", async () => {
    mockAxios.post.mockResolvedValueOnce({ data: SAMPLE_SUITE });

    const created = await createNamedSuite("env-1", {
      name: "Refund release gate",
      description: "Must pass before deploy",
      scenario_keys: ["scn-1", "scn-2"],
    });

    expect(mockAxios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/named-suites/",
      {
        name: "Refund release gate",
        description: "Must pass before deploy",
        scenario_keys: ["scn-1", "scn-2"],
      },
    );
    expect(created).toEqual(SAMPLE_SUITE);
  });

  it("patches a named suite with add_keys, remove_keys, and pin_latest_keys", async () => {
    const updatedSuite: NamedSuite = { ...SAMPLE_SUITE, version: 4 };
    mockAxios.patch.mockResolvedValueOnce({ data: updatedSuite });

    const updated = await updateNamedSuite("env-1", "suite-1", {
      name: "Refund gate v2",
      add_keys: ["scn-3"],
      remove_keys: ["scn-1"],
      pin_latest_keys: ["scn-2"],
    });

    expect(mockAxios.patch).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/named-suites/suite-1/",
      {
        name: "Refund gate v2",
        add_keys: ["scn-3"],
        remove_keys: ["scn-1"],
        pin_latest_keys: ["scn-2"],
      },
    );
    expect(updated.version).toBe(4);
  });

  it("deletes a named suite via DELETE", async () => {
    mockAxios.delete.mockResolvedValueOnce({ status: 204 });

    await deleteNamedSuite("env-1", "suite-1");

    expect(mockAxios.delete).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/named-suites/suite-1/",
    );
  });

  it("throws on empty environmentId or suiteId", async () => {
    await expect(listNamedSuites("")).rejects.toThrow(/environment_id/);
    await expect(deleteNamedSuite("env-1", "")).rejects.toThrow(/suite_id/);
  });

  it("computes behindLatestKeysOf strictly from revs.behind_latest", () => {
    expect(behindLatestKeysOf(SAMPLE_SUITE)).toEqual(["scn-2"]);
    expect(
      behindLatestKeysOf({
        ...SAMPLE_SUITE,
        scenario_keys: ["scn-1"],
      }),
    ).toEqual([]);
  });

  it("extracts user-facing 409 server messages and falls back safely on 5xx, network, or non-showable errors", () => {
    const fallback = "Couldn't create suite. Try again";
    const dupMessage =
      "A suite named 'Smoke' already exists in this environment";

    // Unwrapped customError shape rejected by src/utils/axios interceptor
    expect(
      namedSuiteErrorMessage(
        {
          error: "named_suite_already_exists",
          message: dupMessage,
          retryable: false,
          statusCode: 409,
        },
        fallback,
      ),
    ).toBe(dupMessage);

    // Raw AxiosError shape
    expect(
      namedSuiteErrorMessage(
        {
          message: "Request failed with status code 409",
          response: {
            status: 409,
            data: {
              error: "named_suite_already_exists",
              message: dupMessage,
              retryable: false,
            },
          },
        },
        fallback,
      ),
    ).toBe(dupMessage);

    // DRF detail field on 400
    expect(
      namedSuiteErrorMessage(
        { statusCode: 400, detail: "Suite name cannot be blank." },
        fallback,
      ),
    ).toBe("Suite name cannot be blank.");

    // 5xx collapses to fallback
    expect(
      namedSuiteErrorMessage(
        { statusCode: 500, message: "Internal database failure" },
        fallback,
      ),
    ).toBe(fallback);

    // Network transport failure collapses to fallback
    expect(
      namedSuiteErrorMessage(
        { transportCode: "ERR_NETWORK", message: "Something went wrong" },
        fallback,
      ),
    ).toBe(fallback);

    // Non-showable traceback / multiline collapses to fallback
    expect(
      namedSuiteErrorMessage(
        { statusCode: 400, message: "Traceback:\nline 1" },
        fallback,
      ),
    ).toBe(fallback);

    // Missing message collapses to fallback
    expect(
      namedSuiteErrorMessage(
        { response: { status: 409, data: {} }, message: "Request failed" },
        fallback,
      ),
    ).toBe(fallback);
  });
});

describe("namedSuites React Query hooks", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("useNamedSuites fetches when enabled and stays idle when environmentId is missing", async () => {
    mockAxios.get.mockResolvedValueOnce({ data: { suites: [SAMPLE_SUITE] } });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    const idleHook = renderHook(() => useNamedSuites(null), {
      wrapper: createWrapper(client),
    });
    expect(idleHook.result.current.fetchStatus).toBe("idle");
    expect(mockAxios.get).not.toHaveBeenCalled();

    const activeHook = renderHook(() => useNamedSuites("env-1"), {
      wrapper: createWrapper(client),
    });
    await waitFor(() => expect(activeHook.result.current.isSuccess).toBe(true));
    expect(activeHook.result.current.data).toEqual([SAMPLE_SUITE]);
  });

  it("useNamedSuites surfaces server errors instead of swallowing them", async () => {
    mockAxios.get.mockRejectedValueOnce(new Error("Forbidden"));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    const { result } = renderHook(() => useNamedSuites("env-1"), {
      wrapper: createWrapper(client),
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toBe("Forbidden");
  });

  it("useCreateNamedSuite invalidates suites and scenarios queries before settling", async () => {
    mockAxios.post.mockResolvedValueOnce({ data: SAMPLE_SUITE });
    const client = new QueryClient();
    const resolvers: Array<() => void> = [];
    const invalidateSpy = vi
      .spyOn(client, "invalidateQueries")
      .mockImplementation(
        () =>
          new Promise<void>((resolve) => {
            resolvers.push(resolve);
          }),
      );

    const { result } = renderHook(() => useCreateNamedSuite("env-1"), {
      wrapper: createWrapper(client),
    });

    act(() => {
      result.current.mutate({ name: "Smoke", scenario_keys: ["scn-1"] });
    });

    await waitFor(() => expect(invalidateSpy).toHaveBeenCalledTimes(2));
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: namedSuitesKey("env-1"),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: harnessScenariosListKey("env-1"),
    });
    expect(result.current.isPending).toBe(true);

    await act(async () => {
      resolvers.forEach((resolve) => resolve());
    });
    await waitFor(() => expect(result.current.isPending).toBe(false));
  });

  it("useUpdateNamedSuite and useDeleteNamedSuite invalidate related queries", async () => {
    mockAxios.patch.mockResolvedValueOnce({
      data: { ...SAMPLE_SUITE, version: 4 },
    });
    mockAxios.delete.mockResolvedValueOnce({ status: 204 });
    const client = new QueryClient();
    const invalidateSpy = vi
      .spyOn(client, "invalidateQueries")
      .mockResolvedValue();

    const updateHook = renderHook(() => useUpdateNamedSuite("env-1"), {
      wrapper: createWrapper(client),
    });
    await act(async () => {
      await updateHook.result.current.mutateAsync({
        suiteId: "suite-1",
        pin_latest_keys: ["scn-2"],
      });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: namedSuitesKey("env-1"),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: harnessScenariosListKey("env-1"),
    });

    invalidateSpy.mockClear();

    const deleteHook = renderHook(() => useDeleteNamedSuite("env-1"), {
      wrapper: createWrapper(client),
    });
    await act(async () => {
      await deleteHook.result.current.mutateAsync({ suiteId: "suite-1" });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: namedSuitesKey("env-1"),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: harnessScenariosListKey("env-1"),
    });
  });
});
