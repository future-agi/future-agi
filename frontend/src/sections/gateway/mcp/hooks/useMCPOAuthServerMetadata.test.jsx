import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const get = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => get(...args) },
  endpoints: {
    gateway: {
      mcpOAuthServerMetadata:
        "/agentcc/mcp-oauth/.well-known/openid-configuration",
    },
  },
}));

import { useMCPOAuthServerMetadata } from "./useMCPOAuthServerMetadata";

const wrapper = ({ children }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {children}
  </QueryClientProvider>
);

describe("useMCPOAuthServerMetadata (OME-1889)", () => {
  beforeEach(() => get.mockReset());

  it("reads the gateway MCP OAuth server's metadata from the Django-served path", async () => {
    const doc = {
      issuer: "https://api.example.test/agentcc/mcp-oauth",
      authorization_endpoint:
        "https://api.example.test/agentcc/mcp-oauth/authorize",
      token_endpoint: "https://api.example.test/agentcc/mcp-oauth/token",
    };
    get.mockResolvedValue({ data: doc });
    const { result } = renderHook(() => useMCPOAuthServerMetadata(), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(get.mock.calls[0][0]).toBe(
      "/agentcc/mcp-oauth/.well-known/openid-configuration",
    );
    expect(result.current.data).toEqual(doc);
  });

  it("refuses another authorization server's document (the platform MCP server)", async () => {
    get.mockResolvedValue({
      data: {
        issuer: "https://api.example.test",
        authorization_endpoint: "https://api.example.test/authorize",
        token_endpoint: "https://api.example.test/token",
      },
    });
    const { result } = renderHook(() => useMCPOAuthServerMetadata(), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBeNull();
  });

  it("does not request while disabled", () => {
    renderHook(() => useMCPOAuthServerMetadata({ enabled: false }), {
      wrapper,
    });
    expect(get).not.toHaveBeenCalled();
  });
});
