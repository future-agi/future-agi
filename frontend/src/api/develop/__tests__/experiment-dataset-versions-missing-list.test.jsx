// OME-900: useExperimentDatasetVersions must report a missing or non-array
// result.versions list as one stable error (not throw in an inline select on
// every render and freeze Run experiment in a render loop), and never as empty
// history.
// Module mocks follow experiment-wizard-versions-read.test.jsx.
import React from "react";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import client, { endpoints } from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useExperimentDatasetVersions } from "../experiment-create";

const unreleased = vi.hoisted(() => ({ shown: true }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get SHOW_UNRELEASED_PARTS() {
      return unreleased.shown;
    },
  };
});

vi.mock(
  "src/sections/develop-detail/Experiment/RunExperimentFormSkeleton",
  () => ({
    default: () => <div data-testid="source-loading">Loading</div>,
  }),
);
vi.mock("src/utils/Mixpanel", () => ({ resetUser: vi.fn() }));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));
vi.mock("src/config-global", () => ({ HOST_API: "https://offline.invalid" }));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: vi.fn(),
  getRefreshToken: vi.fn(),
  getRememberMe: vi.fn(),
  processQueue: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setIsRefreshing: vi.fn(),
  setSession: vi.fn(),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: vi.fn(),
  getDatasetQueryOptions: vi.fn(),
}));
vi.mock("src/sections/develop-detail/Experiment/useCreateAdmission", () => ({
  useCreateAdmission: vi.fn(),
}));

const DATASET = "0b5b7b9e-4444-4c8f-9a8e-0e2f8d1d2c3a";
const VERSIONS_URL = endpoints.develop.versions.list(DATASET);
const originalAdapter = client.defaults.adapter;

let queryClient;
let adapter;

/* eslint-disable react/prop-types */
function Wrapper({ children }) {
  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}
/* eslint-enable react/prop-types */

beforeEach(() => {
  unreleased.shown = true;
  setLaunchOverrideForTest({ launch: true });
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  adapter = vi.fn(async (config) => ({
    status: 200,
    statusText: "OK",
    headers: {},
    config,
    data: { status: true, result: {} },
  }));
  client.defaults.adapter = adapter;
});

afterEach(() => {
  cleanup();
  client.defaults.adapter = originalAdapter;
  setLaunchOverrideForTest(null);
  unreleased.shown = true;
  queryClient.clear();
});

describe("useExperimentDatasetVersions when the reply has no array versions list", () => {
  it.each([
    ["a missing result.versions key", { status: true, result: {} }],
    ["a missing result envelope", { status: true }],
    ["a null versions field", { status: true, result: { versions: null } }],
    [
      "a non-array string versions field",
      { status: true, result: { versions: "unavailable" } },
    ],
    ["a non-array object versions field", { status: true, result: { versions: {} } }],
    ["a failure envelope", { status: false, result: { versions: [] } }],
    ["a reply with no status", { result: { versions: [] } }],
  ])(
    "reports %s as one stable error with no render loop",
    async (_label, body) => {
      adapter.mockImplementation(async (config) => ({
        status: 200,
        statusText: "OK",
        headers: {},
        config,
        data: body,
      }));

      let renders = 0;
      const { result, rerender } = renderHook(
        () => {
          renders += 1;
          return useExperimentDatasetVersions(DATASET);
        },
        { wrapper: Wrapper },
      );

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.isSuccess).toBe(false);
      expect(result.current.data).toBeUndefined();
      const settledError = result.current.error;
      const settledRenders = renders;

      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 40));
      });
      expect(renders).toBe(settledRenders);

      // Re-rendering keeps the same error object and adds exactly one render.
      rerender();
      expect(result.current.error).toBe(settledError);
      expect(renders).toBe(settledRenders + 1);
      expect(
        adapter.mock.calls.filter(([config]) => config.url === VERSIONS_URL),
      ).toHaveLength(1);
    },
  );

  it("returns the versions list from a well-formed reply", async () => {
    const versions = [{ id: "v-1", name: "Version 1" }];
    adapter.mockImplementation(async (config) => ({
      status: 200,
      statusText: "OK",
      headers: {},
      config,
      data: { status: true, result: { versions } },
    }));

    const { result } = renderHook(() => useExperimentDatasetVersions(DATASET), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(versions);
  });
});
