import React from "react";
import { describe, expect, it, vi } from "vitest";
import { renderHook } from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { handleError } from "src/utils/queryErrorHandler";
import { act, waitFor } from "@testing-library/react";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import {
  useRemoveMCPServer,
  useUpdateMCPGuardrails,
  useUpdateMCPServer,
} from "./useMCPConfig";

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
      updateMcpServer: (id) => `/gateway/${id}/mcp/server/update`,
      removeMcpServer: (id) => `/gateway/${id}/mcp/server/remove`,
      updateMcpGuardrails: (id) => `/gateway/${id}/mcp/guardrails/update`,
    },
  },
}));

describe("MCP config mutations", () => {
  // AddMCPServerDialog closes in its mutate() onSuccess, and Edit in the
  // servers tab reads config.mcp from the cached gateway config, so the
  // mutation must not settle before that config is re-read.
  it.each([
    [
      "useUpdateMCPServer",
      useUpdateMCPServer,
      { gatewayId: "gw-1", serverId: "search", config: {} },
    ],
    [
      "useRemoveMCPServer",
      useRemoveMCPServer,
      { gatewayId: "gw-1", serverId: "search" },
    ],
    [
      "useUpdateMCPGuardrails",
      useUpdateMCPGuardrails,
      { gatewayId: "gw-1", config: {} },
    ],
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

describe("removing a server that the server refuses", () => {
  const run = async (error) => {
    enqueueSnackbar.mockReset();
    post.mockReset();
    post.mockRejectedValue(error);
    // The app-wide handler from src/app.jsx, so a second toast would show.
    const client = new QueryClient({
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: { mutations: { retry: false } },
    });
    const { result } = renderHook(() => useRemoveMCPServer(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(async () => {
      result.current.mutate({ gatewayId: "gw-1", serverId: "search" });
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
  };

  it("shows the server's reason once", async () => {
    // R-LIT classified (API copy): a refused remove names its reason.
    const reason = "MCP server 'search' is used by the key policy 'support'.";
    await run(
      Object.assign(new Error(reason), {
        statusCode: 400,
        message: reason,
        result: reason,
      }),
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(reason, { variant: "error" });
  });

  it("falls back to a fixed sentence when the server gives no reason", async () => {
    await run(Object.assign(new Error("Network Error"), { statusCode: 502 }));
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Could not remove the server. Try again.",
      { variant: "error" },
    );
  });
});
