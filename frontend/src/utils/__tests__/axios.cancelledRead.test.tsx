import { CanceledError, type InternalAxiosRequestConfig } from "axios";
import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  toast: vi.fn(),
  track: vi.fn(),
  log: vi.fn(),
  clearTokens: vi.fn(),
  setSession: vi.fn(),
  refreshTokenRequest: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<typeof import("notistack")>()),
  enqueueSnackbar: mocks.toast,
}));
vi.mock("src/utils/PostHog/posthog", () => ({
  trackPostHogEvent: mocks.track,
  resetPostHogUser: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { debug: mocks.log, warn: mocks.log, error: mocks.log },
}));
vi.mock("src/api/contracts/openapi-contract-lazy", () => ({
  checkRequestContract: (config: unknown) => config,
  checkResponseContract: (response: unknown) => response,
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: mocks.clearTokens,
  getIsRefreshing: () => false,
  getRefreshToken: () => "synthetic-refresh",
  getRememberMe: () => true,
  hasRefreshCredential: () => true,
  processQueue: vi.fn(),
  refreshTokenRequest: mocks.refreshTokenRequest,
  setIsRefreshing: vi.fn(),
  setSession: mocks.setSession,
}));

import client from "../axios";
import { handleError } from "../queryErrorHandler";

const PATH = "/simulate/api/harness-environments/";
const FORCED_EVENTS = ["2fa-enforcement-block", "no-workspace-access"];

const originalAdapter = client.defaults.adapter;
const adapter = vi.fn();
const forcedEvent = vi.fn();

// As the browser's adapter does: the request ends only when it is aborted.
const untilAborted = (config: InternalAxiosRequestConfig) =>
  new Promise((_resolve, reject) => {
    config.signal?.addEventListener?.("abort", () =>
      reject(Object.assign(new CanceledError(), { config })),
    );
  });

const failure = (
  config: InternalAxiosRequestConfig,
  status: number,
  data: object,
) => Promise.reject({ config, response: { status, data, config } });

const expectNoFailureHandling = () => {
  expect(mocks.toast).not.toHaveBeenCalled();
  expect(mocks.track).not.toHaveBeenCalled();
  expect(mocks.log).not.toHaveBeenCalled();
  expect(mocks.clearTokens).not.toHaveBeenCalled();
  expect(forcedEvent).not.toHaveBeenCalled();
  expect(window.location.pathname).toBe("/");
};

beforeEach(() => {
  vi.clearAllMocks();
  adapter.mockReset().mockImplementation(untilAborted);
  client.defaults.adapter = adapter;
  FORCED_EVENTS.forEach((name) => window.addEventListener(name, forcedEvent));
});

afterEach(() => {
  client.defaults.adapter = originalAdapter;
  FORCED_EVENTS.forEach((name) =>
    window.removeEventListener(name, forcedEvent),
  );
});

describe("a cancelled request", () => {
  it("rejects as cancelled, with none of the failure handling", async () => {
    const controller = new AbortController();
    const read = client.get(PATH, { signal: controller.signal });
    await vi.waitFor(() => expect(adapter).toHaveBeenCalledOnce());
    controller.abort();

    await expect(read).rejects.toMatchObject({
      statusCode: undefined,
      transportCode: "ERR_CANCELED",
    });
    expect(mocks.refreshTokenRequest).not.toHaveBeenCalled();
    expect(mocks.setSession).not.toHaveBeenCalled();
    expectNoFailureHandling();
  });

  it("does not sign the person out when it is cancelled during a token refresh", async () => {
    let finishRefresh: (value: unknown) => void = () => {};
    mocks.refreshTokenRequest.mockReturnValue(
      new Promise((resolve) => {
        finishRefresh = resolve;
      }),
    );
    adapter.mockImplementationOnce((config: InternalAxiosRequestConfig) =>
      failure(config, 401, { code: "not_authenticated" }),
    );
    const controller = new AbortController();
    const read = client.get(PATH, { signal: controller.signal });
    await vi.waitFor(() =>
      expect(mocks.refreshTokenRequest).toHaveBeenCalledOnce(),
    );
    controller.abort();
    finishRefresh({ data: { access: "synthetic-new-token" } });

    await expect(read).rejects.toMatchObject({ transportCode: "ERR_CANCELED" });
    expect(adapter).toHaveBeenCalledOnce();
    expect(mocks.setSession).toHaveBeenCalledWith("synthetic-new-token");
    expectNoFailureHandling();
  });
});

describe("a query whose last screen leaves while it reads", () => {
  const KEY = ["cancelled-read"];

  const setup = () => {
    const queryClient = new QueryClient({
      queryCache: new QueryCache({ onError: handleError }),
      defaultOptions: { queries: { retry: 2, retryDelay: 1 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const open = () =>
      renderHook(
        () =>
          useQuery({
            queryKey: KEY,
            queryFn: async ({ signal }) =>
              (await client.get(PATH, { signal })).data,
          }),
        { wrapper },
      );
    return { queryClient, open };
  };

  const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

  it("is not retried, reported or kept as a failure", async () => {
    const { queryClient, open } = setup();
    const { unmount } = open();
    await waitFor(() => expect(adapter).toHaveBeenCalledOnce());

    unmount();
    await settle();

    expect(adapter).toHaveBeenCalledOnce();
    expect(queryClient.getQueryState(KEY)).toMatchObject({
      status: "pending",
      fetchStatus: "idle",
      error: null,
    });
    expectNoFailureHandling();
  });

  it("keeps the answer it had, and reads again when the screen is back", async () => {
    const { queryClient, open } = setup();
    const answer = (data: string) => (config: InternalAxiosRequestConfig) =>
      Promise.resolve({ status: 200, data, headers: {}, config });
    adapter.mockImplementationOnce(answer("first"));
    const { result, unmount } = open();
    await waitFor(() => expect(result.current.data).toBe("first"));

    act(() => {
      queryClient.invalidateQueries({ queryKey: KEY });
    });
    await waitFor(() => expect(adapter).toHaveBeenCalledTimes(2));
    unmount();
    await settle();
    expect(queryClient.getQueryState(KEY)).toMatchObject({
      status: "success",
      data: "first",
      fetchStatus: "idle",
      isInvalidated: true,
    });

    adapter.mockImplementationOnce(answer("second"));
    const again = open();
    expect(again.result.current.data).toBe("first");
    await waitFor(() => expect(again.result.current.data).toBe("second"));
    expectNoFailureHandling();
  });

  it("still retries and reports a read that fails", async () => {
    const { open } = setup();
    adapter.mockImplementation((config: InternalAxiosRequestConfig) =>
      failure(config, 400, { result: "Bad request" }),
    );
    const { result } = open();
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(adapter).toHaveBeenCalledTimes(3);
    expect(mocks.toast).toHaveBeenCalledOnce();
  });
});
