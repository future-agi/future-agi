import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { renderHook } from "src/utils/test-utils";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, waitFor } from "@testing-library/react";
import { handleError } from "src/utils/queryErrorHandler";
import {
  asRequestError,
  gatewayConfigRefreshFailed,
  useFetchProviderModels,
  useGatewayConfig,
  useReloadConfig,
  useRemoveBudget,
  useRemoveProvider,
  useSetBudget,
  useToggleGuardrail,
  useUpdateConfig,
  useUpdateGuardrail,
  useUpdateProvider,
} from "./useGatewayConfig";

const { post, get, enqueueSnackbar } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar }));
vi.mock("src/utils/axios", () => ({
  default: { post, get },
  endpoints: {
    gateway: {
      config: (id) => `/gateway/${id}/config`,
      updateProvider: (id) => `/gateway/${id}/provider/update`,
      removeProvider: (id) => `/gateway/${id}/provider/remove`,
      toggleGuardrail: (id) => `/gateway/${id}/guardrail/toggle`,
      updateGuardrail: (id) => `/gateway/${id}/guardrail/update`,
      setBudget: (id) => `/gateway/${id}/budget/set`,
      removeBudget: (id) => `/gateway/${id}/budget/remove`,
      updateConfig: (id) => `/gateway/${id}/config/update`,
      reload: (id) => `/gateway/${id}/reload`,
      providerCredentials: { fetchModels: "/gateway/provider/models" },
    },
  },
}));

const wrapper = ({ children }) => {
  const client = new QueryClient({
    // Errors are asserted on the mutateAsync promise; the cache-level handler
    // just keeps React Query's own rejection from surfacing as unhandled.
    mutationCache: new MutationCache({ onError: () => {} }),
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
};

const save = () => {
  const { result } = renderHook(() => useUpdateProvider(), { wrapper });
  return result.current.mutateAsync({
    gatewayId: "gw-1",
    name: "openai",
    config: {},
  });
};

describe("asRequestError", () => {
  it("turns an axios timeout into an actionable message", () => {
    const timeout = Object.assign(new Error("timeout of 30000ms exceeded"), {
      code: "ECONNABORTED",
    });

    expect(asRequestError(timeout, "Saving the provider").message).toMatch(
      /Saving the provider timed out — the gateway did not respond/,
    );
    expect(asRequestError(timeout, "Saving the provider").cause).toBe(timeout);
  });

  it("leaves ordinary server errors untouched", () => {
    const conflict = new Error("Provider already exists");

    expect(asRequestError(conflict, "Saving the provider")).toBe(conflict);
  });
});

describe("useUpdateProvider", () => {
  beforeEach(() => post.mockReset());

  it("bounds the request so a stalled gateway cannot hang the Save button", async () => {
    post.mockResolvedValue({ data: { result: {} } });

    await save();

    expect(post.mock.calls[0][2]).toEqual({ timeout: 30000 });
  });

  it("finishes only once the provider config has been re-read", async () => {
    const providersWithPrefix = (prefix) => ({
      data: { result: { providers: { openai: { api_path_prefix: prefix } } } },
    });
    get.mockReset();
    get.mockResolvedValueOnce(providersWithPrefix("/openai/v1"));
    post.mockResolvedValue({ data: { result: { action: "updated" } } });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const clientWrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => ({ config: useGatewayConfig("gw-1"), update: useUpdateProvider() }),
      { wrapper: clientWrapper },
    );
    await waitFor(() => expect(result.current.config.data).toBeTruthy());

    // The re-read answers after the save does, as it would over the network.
    get.mockImplementationOnce(
      () =>
        new Promise((resolve) =>
          setTimeout(() => resolve(providersWithPrefix("")), 20),
        ),
    );
    let prefixSeenOnSuccess;
    await act(async () => {
      await new Promise((resolve) =>
        result.current.update.mutate(
          {
            gatewayId: "gw-1",
            name: "openai",
            config: { api_path_prefix: "" },
          },
          {
            // Where AddProviderDialog closes; Edit reads the cache after this.
            onSuccess: () => {
              prefixSeenOnSuccess = client.getQueryData([
                "agentcc-gateway-config",
                "gw-1",
              ]).providers.openai.api_path_prefix;
              resolve();
            },
          },
        ),
      );
    });

    expect(prefixSeenOnSuccess).toBe("");
  });
});

describe("gatewayConfigRefreshFailed", () => {
  // The save POST and the config re-read are two calls. invalidateQueries
  // resolves either way, so without this the dialog cannot tell a clean save
  // from one whose screen is now stale.
  const renderConfig = () => {
    const client = new QueryClient({
      queryCache: new QueryCache({ onError: () => {} }),
      defaultOptions: { queries: { retry: false } },
    });
    const clientWrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useGatewayConfig("gw-1"), {
      wrapper: clientWrapper,
    });
    return { client, result };
  };

  it("is false when the config has been re-read", async () => {
    get.mockReset();
    get.mockResolvedValue({ data: { result: { version: 1 } } });

    const { client, result } = renderConfig();
    await waitFor(() => expect(result.current.data).toBeTruthy());

    expect(gatewayConfigRefreshFailed(client)).toBe(false);
  });

  it("is true when the re-read failed", async () => {
    get.mockReset();
    get.mockRejectedValue(new Error("gateway unreachable"));

    const { client, result } = renderConfig();
    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(gatewayConfigRefreshFailed(client)).toBe(true);
  });
});

describe("config mutations", () => {
  // Each dialog closes in its mutate() onSuccess, and Edit reads the cached
  // config, so the mutation must not settle before the config is re-read.
  it.each([
    ["useRemoveProvider", useRemoveProvider, { gatewayId: "gw-1", name: "x" }],
    [
      "useToggleGuardrail",
      useToggleGuardrail,
      { gatewayId: "gw-1", name: "pii", enabled: false },
    ],
    [
      "useUpdateGuardrail",
      useUpdateGuardrail,
      { gatewayId: "gw-1", name: "pii", config: {} },
    ],
    [
      "useSetBudget",
      useSetBudget,
      { gatewayId: "gw-1", level: "org", config: {} },
    ],
    ["useRemoveBudget", useRemoveBudget, { gatewayId: "gw-1", level: "org" }],
    ["useUpdateConfig", useUpdateConfig, { gatewayId: "gw-1", config: {} }],
    ["useReloadConfig", useReloadConfig, "gw-1"],
  ])(
    "%s finishes only once the config has been re-read",
    async (_, useHook, variables) => {
      get.mockReset();
      get.mockResolvedValueOnce({ data: { result: { version: 1 } } });
      post.mockResolvedValue({ data: { result: {} } });

      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const clientWrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      const { result } = renderHook(
        () => ({ config: useGatewayConfig("gw-1"), mutation: useHook() }),
        { wrapper: clientWrapper },
      );
      await waitFor(() => expect(result.current.config.data).toBeTruthy());

      get.mockImplementationOnce(
        () =>
          new Promise((resolve) =>
            setTimeout(() => resolve({ data: { result: { version: 2 } } }), 20),
          ),
      );
      let versionSeenOnSuccess;
      await act(async () => {
        await new Promise((resolve) =>
          result.current.mutation.mutate(variables, {
            onSuccess: () => {
              versionSeenOnSuccess = client.getQueryData([
                "agentcc-gateway-config",
                "gw-1",
              ]).version;
              resolve();
            },
          }),
        );
      });

      expect(versionSeenOnSuccess).toBe(2);
    },
  );
});

describe("useFetchProviderModels", () => {
  beforeEach(() => {
    post.mockReset();
    enqueueSnackbar.mockClear();
  });

  const fetchWith = (vars) => {
    post.mockResolvedValue({ data: { result: { models: [] } } });
    const { result } = renderHook(() => useFetchProviderModels(), { wrapper });
    return result.current.mutateAsync(vars);
  };

  it("sends the stored provider's prefix so discovery probes the right path", async () => {
    await fetchWith({
      providerName: "perplexity",
      apiFormat: "openai",
      apiPathPrefix: "/openai/v1",
    });

    expect(post.mock.calls[0][1]).toEqual({
      provider_name: "perplexity",
      api_format: "openai",
      api_path_prefix: "/openai/v1",
    });
  });

  it("keeps an explicitly empty prefix, which is the headline case", async () => {
    await fetchWith({
      baseUrl: "https://provider.example",
      apiKey: "sk-test",
      apiFormat: "openai",
      apiPathPrefix: "",
    });

    expect(post.mock.calls[0][1]).toEqual({
      base_url: "https://provider.example",
      api_key: "sk-test",
      api_format: "openai",
      api_path_prefix: "",
    });
  });

  it("omits the prefix for a non-OpenAI format, as saving does", async () => {
    await fetchWith({
      baseUrl: "https://api.anthropic.com",
      apiKey: "sk-ant",
      apiFormat: "anthropic",
      apiPathPrefix: "/v1",
    });

    expect(post.mock.calls[0][1]).not.toHaveProperty("api_path_prefix");
  });

  // The error bodies fetch_models sends when the provider refuses, fails or
  // times out, as the axios interceptor rejects with them.
  const lookupFailure = (statusCode, code, message) => ({
    status: false,
    code,
    detail: message,
    message,
    error: message,
    result: message,
    statusCode,
  });

  it.each([
    [
      "a rejected key",
      lookupFailure(
        502,
        "provider_auth_rejected",
        "Provider denied model lookup. Check the API key and permissions.",
      ),
    ],
    [
      "a provider error",
      lookupFailure(
        502,
        "error",
        "Could not load the provider's models. Check the base URL or enter model IDs manually.",
      ),
    ],
    [
      "a provider timeout",
      lookupFailure(
        504,
        "provider_timeout",
        "Model lookup timed out. Check the provider's base URL and try again, or enter model IDs manually.",
      ),
    ],
  ])(
    "leaves %s to the dialog instead of the app-wide toast",
    async (_, failure) => {
      post.mockRejectedValue(failure);
      // Same app-wide mutation error handler as src/app.jsx.
      const client = new QueryClient({
        mutationCache: new MutationCache({ onError: handleError }),
        defaultOptions: { mutations: { retry: false } },
      });
      const appWrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      const { result } = renderHook(() => useFetchProviderModels(), {
        wrapper: appWrapper,
      });

      await act(async () => {
        await expect(
          result.current.mutateAsync({
            baseUrl: "https://provider.example",
            apiKey: "sk-test",
            apiFormat: "openai",
          }),
        ).rejects.toEqual(failure);
      });

      expect(enqueueSnackbar).not.toHaveBeenCalled();
      // The handler does toast this error, generically, for a mutation that
      // does not report its own failures, so the silence above comes from the
      // hook.
      handleError(failure);
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith("Something went wrong", {
        variant: "error",
      });
    },
  );
});

describe("duplicate provider save", () => {
  it("shows one toast, not two, when a duplicate provider is refused", async () => {
    enqueueSnackbar.mockReset();
    const message = 'A provider named "openai" already exists.';
    const duplicate = Object.assign(new Error(message), {
      statusCode: 409,
      result: message,
    });
    post.mockRejectedValue(duplicate);
    // Same app-wide mutation error handler as src/app.jsx.
    const client = new QueryClient({
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: { mutations: { retry: false } },
    });
    const appWrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useUpdateProvider(), {
      wrapper: appWrapper,
    });

    // The caller (AddProviderDialog) toasts the failure in its own onError.
    let caught;
    await act(async () => {
      try {
        await result.current.mutateAsync(
          { gatewayId: "gw-1", name: "openai", config: { create_only: true } },
          {
            onError: (err) => enqueueSnackbar(err.result, { variant: "error" }),
          },
        );
      } catch (err) {
        caught = err;
      }
    });

    expect(caught).toBe(duplicate);

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      'A provider named "openai" already exists.',
      { variant: "error" },
    );
  });
});

describe("failed save toast", () => {
  // The app-wide handler from src/app.jsx, so a second toast would show.
  const appClient = () =>
    new QueryClient({
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: { mutations: { retry: false } },
    });

  const failSave = async (useHook, variables, error) => {
    enqueueSnackbar.mockReset();
    post.mockReset();
    post.mockRejectedValue(error);
    const client = appClient();
    const { result } = renderHook(() => useHook(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(async () => {
      result.current.mutate(variables);
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
  };

  // R-LIT classified (API copy): a refused save's 400 names the field.
  const REFUSED =
    "The gateway cannot accept this config. routing.strategy: Input should be 'round_robin' or 'weighted'";
  const refusal = () =>
    Object.assign(new Error(REFUSED), {
      statusCode: 400,
      message: REFUSED,
      result: REFUSED,
    });

  it.each([
    ["useUpdateConfig", useUpdateConfig, { gatewayId: "gw-1", config: {} }],
    [
      "useUpdateGuardrail",
      useUpdateGuardrail,
      { gatewayId: "gw-1", name: "pii", config: {} },
    ],
    ["useRemoveBudget", useRemoveBudget, { gatewayId: "gw-1", level: "org" }],
  ])(
    "%s shows the server's reason once, without the app-wide toast",
    async (_, useHook, variables) => {
      await failSave(useHook, variables, refusal());
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(REFUSED, {
        variant: "error",
      });
    },
  );

  it.each([
    [
      "useUpdateConfig",
      useUpdateConfig,
      { gatewayId: "gw-1", config: {} },
      "Could not save the config. Try again.",
    ],
    [
      "useUpdateGuardrail",
      useUpdateGuardrail,
      { gatewayId: "gw-1", name: "pii", config: {} },
      "Could not save the guardrail. Try again.",
    ],
    [
      "useRemoveBudget",
      useRemoveBudget,
      { gatewayId: "gw-1", level: "org" },
      "Could not remove the budget. Try again.",
    ],
  ])(
    "%s falls back to its own sentence when the server gives no reason",
    async (_, useHook, variables, fallback) => {
      // A 500 with no message it is safe to show.
      await failSave(
        useHook,
        variables,
        Object.assign(new Error("Request failed"), { statusCode: 500 }),
      );
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(fallback, {
        variant: "error",
      });
    },
  );

  it("shows a save the gateway did not apply as one warning, not an error", async () => {
    enqueueSnackbar.mockReset();
    post.mockReset();
    get.mockResolvedValue({ data: { result: {} } });
    post.mockResolvedValue({
      data: {
        result: { gateway_synced: false, gateway_warning: "gateway is down" },
      },
    });
    const client = appClient();
    const { result } = renderHook(() => useUpdateConfig(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(async () => {
      result.current.mutate({ gatewayId: "gw-1", config: {} });
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Saved, but the gateway did not apply it: gateway is down",
      { variant: "warning" },
    );
  });

  it("leaves a hook without errorToast to its callers and the app-wide handler", async () => {
    await failSave(
      useRemoveProvider,
      { gatewayId: "gw-1", name: "x" },
      refusal(),
    );
    // Only the app-wide handler's toast.
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });
});
