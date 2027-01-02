import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { MutationCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import {
  isMCPFirewallConflict,
  useMCPFirewallPatch,
} from "./useMCPFirewallPatch";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));

function makeWrapper(queryClient) {
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("useMCPFirewallPatch", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("sends expected_version and invalidates org-config + gateway-config caches on 200", async () => {
    axios.post.mockResolvedValue({
      data: { result: { version: 8, gateway_synced: true } },
    });
    const queryClient = new QueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useMCPFirewallPatch(), {
      wrapper: makeWrapper(queryClient),
    });

    await act(async () => {
      await result.current.mutateAsync({
        gatewayId: "gw-1",
        patch: {
          flow_control: { mode: "enforce", on_egress_after_taint: "deny" },
        },
        expectedVersion: 7,
      });
    });

    expect(axios.post).toHaveBeenCalledWith(
      "/agentcc/gateways/gw-1/update-config/",
      {
        mcp: {
          flow_control: { mode: "enforce", on_egress_after_taint: "deny" },
        },
        expected_version: 7,
      },
      { timeout: 30000 },
    );
    const invalidatedKeys = invalidateSpy.mock.calls.map(
      ([arg]) => arg.queryKey[0],
    );
    expect(invalidatedKeys).toEqual(
      expect.arrayContaining([
        "agentcc-org-config",
        "agentcc-gateway-config",
        "agentcc-org-config-history",
        "agentcc-mcp-status",
        "agentcc-mcp-tools",
      ]),
    );
  });

  it("still invalidates org-config and gateway-config caches when gateway_synced is false (P1-6)", async () => {
    axios.post.mockResolvedValue({
      data: {
        result: {
          version: 9,
          gateway_synced: false,
          gateway_warning: "gateway unreachable",
        },
      },
    });
    const queryClient = new QueryClient();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useMCPFirewallPatch(), {
      wrapper: makeWrapper(queryClient),
    });

    let returned;
    await act(async () => {
      returned = await result.current.mutateAsync({
        gatewayId: "gw-1",
        patch: { scanning: { shadow: false } },
      });
    });

    expect(returned).toEqual({
      version: 9,
      gateway_synced: false,
      gateway_warning: "gateway unreachable",
    });
    const invalidatedKeys = invalidateSpy.mock.calls.map(
      ([arg]) => arg.queryKey[0],
    );
    expect(invalidatedKeys).toEqual(
      expect.arrayContaining([
        "agentcc-org-config",
        "agentcc-gateway-config",
        "agentcc-mcp-status",
      ]),
    );
  });

  it("wraps timeouts via asRequestError and marks meta.errorHandled (P2-F)", async () => {
    const timeoutErr = Object.assign(new Error("timeout of 30000ms exceeded"), {
      code: "ECONNABORTED",
    });
    axios.post.mockRejectedValue(timeoutErr);
    const onMutationError = vi.fn();
    const queryClient = new QueryClient({
      mutationCache: new MutationCache({
        onError: (err, _vars, _ctx, mutation) => {
          onMutationError(err?.message, mutation?.options?.meta);
        },
      }),
      defaultOptions: { mutations: { retry: false } },
    });

    const { result } = renderHook(() => useMCPFirewallPatch(), {
      wrapper: makeWrapper(queryClient),
    });

    let caught = null;
    await act(async () => {
      try {
        await result.current.mutateAsync({
          gatewayId: "gw-1",
          patch: { scanning: { shadow: false } },
        });
      } catch (err) {
        caught = err;
      }
    });

    expect(caught?.message).toMatch(/Saving MCP firewall settings timed out/);
    expect(caught?.cause).toBe(timeoutErr);
    expect(onMutationError).toHaveBeenCalledWith(
      expect.stringMatching(/Saving MCP firewall settings timed out/),
      { errorHandled: true },
    );
  });

  it("detects HTTP 409 conflicts accurately (P1-2)", () => {
    expect(isMCPFirewallConflict({ response: { status: 409 } })).toBe(true);
    expect(isMCPFirewallConflict({ statusCode: 409 })).toBe(true);
    expect(
      isMCPFirewallConflict({
        response: { data: { code: "active_version_conflict" } },
      }),
    ).toBe(true);
    expect(isMCPFirewallConflict({ response: { status: 400 } })).toBe(false);
    expect(isMCPFirewallConflict(null)).toBe(false);
  });
});
