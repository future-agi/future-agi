import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  CATALOG_QUERY_KEY,
  useConnectorCatalog,
} from "../hooks/useConnectorCatalog";

const { api } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

vi.mock("src/utils/axios", () => ({
  default: api,
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
    },
  },
}));

vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ catalog: true }),
  useMCPReleaseGuard: () => () => {},
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "viewer-test" },
  }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-pagination-test" }),
}));

let client;
beforeEach(() => {
  vi.resetAllMocks();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("W21-CON-013: useConnectorCatalog parallel multi-page fetch", () => {
  it("fetches pages 2..13 in bounded parallel batches and preserves exact page ordering", async () => {
    const TOTAL_PAGES = 13;
    let inFlight = 0;
    let maxInFlight = 0;

    api.get.mockImplementation(async (_url, { params }) => {
      const { page } = params;
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((resolve) => setTimeout(resolve, 10));
      inFlight -= 1;
      return {
        data: {
          results: [{ id: `app-p${page}`, name: `App Page ${page}` }],
          next: page < TOTAL_PAGES ? `/agentcc/connectors/catalog/?page=${page + 1}` : null,
          total_pages: TOTAL_PAGES,
          catalog: { version: "v1" },
        },
      };
    });

    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useConnectorCatalog({ gatewayId: "gw-1" }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(api.get).toHaveBeenCalledTimes(TOTAL_PAGES);
    expect(maxInFlight).toBeGreaterThan(1);
    expect(maxInFlight).toBeLessThanOrEqual(6);
    expect(result.current.data.apps.map((a) => a.id)).toEqual(
      Array.from({ length: TOTAL_PAGES }, (_, idx) => `app-p${idx + 1}`),
    );
  });

  it("falls back to sequential cursor paging when total_pages is omitted", async () => {
    api.get.mockImplementation(async (_url, { params }) => {
      const { page } = params;
      return {
        data: {
          results: [{ id: `cursor-p${page}`, name: `Cursor ${page}` }],
          next: page < 3 ? `/agentcc/connectors/catalog/?page=${page + 1}` : null,
        },
      };
    });

    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useConnectorCatalog({ gatewayId: "gw-2" }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(api.get).toHaveBeenCalledTimes(3);
    expect(result.current.data.apps.map((a) => a.id)).toEqual([
      "cursor-p1",
      "cursor-p2",
      "cursor-p3",
    ]);
  });

  it("renders page 1 immediately and clears isLoading while pages 2..N load progressively", async () => {
    let releaseRest;
    const restGate = new Promise((resolve) => {
      releaseRest = resolve;
    });

    api.get.mockImplementation(async (_url, { params }) => {
      const { page } = params;
      if (page > 1) {
        await restGate;
      }
      return {
        data: {
          results: [{ id: `prog-p${page}`, name: `Progressive ${page}` }],
          next: page < 3 ? `/agentcc/connectors/catalog/?page=${page + 1}` : null,
          total_pages: 3,
          catalog: { version: "v1" },
        },
      };
    });

    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useConnectorCatalog({ gatewayId: "gw-prog" }),
      { wrapper },
    );

    // Page 1 must clear isLoading and render immediately while pages 2..3 are still pending.
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.data.apps.map((a) => a.id)).toEqual(["prog-p1"]);
    expect(result.current.isLoadingMore).toBe(true);

    // Release remaining pages and verify full ordered list arrives cleanly.
    releaseRest();
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.isLoadingMore).toBe(false);
    expect(result.current.data.apps.map((a) => a.id)).toEqual([
      "prog-p1",
      "prog-p2",
      "prog-p3",
    ]);
  });

  it("keeps pages 2..N in cache while refetching an already-loaded multi-page catalog", async () => {
    let round = 1;
    let releaseRefetchRest;
    const refetchRestGate = new Promise((resolve) => {
      releaseRefetchRest = resolve;
    });
    let refetchPage1Resolved;
    const refetchPage1Done = new Promise((resolve) => {
      refetchPage1Resolved = resolve;
    });

    api.get.mockImplementation(async (_url, { params }) => {
      const { page } = params;
      const currentRound = round;
      if (currentRound === 2 && page > 1) {
        await refetchRestGate;
      }
      const response = {
        data: {
          results: [
            {
              id: `app-p${page}`,
              name: `App Page ${page} r${currentRound}`,
            },
          ],
          next: page < 3 ? `/agentcc/connectors/catalog/?page=${page + 1}` : null,
          total_pages: 3,
          catalog: { version: `v${currentRound}` },
        },
      };
      if (currentRound === 2 && page === 1) {
        refetchPage1Resolved();
      }
      return response;
    });

    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useConnectorCatalog({ gatewayId: "gw-refetch" }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isComplete).toBe(true));
    expect(result.current.data.apps.map((a) => a.id)).toEqual([
      "app-p1",
      "app-p2",
      "app-p3",
    ]);

    // Trigger a catalog refetch (e.g. after a refused connector add).
    round = 2;
    const refetchPromise = client.invalidateQueries({
      queryKey: CATALOG_QUERY_KEY,
    });
    await refetchPage1Done;
    // Allow microtasks after page 1 resolves to flush.
    await new Promise((resolve) => setTimeout(resolve, 10));

    // Later-page apps must remain present in cache while pages 2..3 are still in flight.
    expect(result.current.data.apps.map((a) => a.id)).toEqual([
      "app-p1",
      "app-p2",
      "app-p3",
    ]);

    releaseRefetchRest();
    await refetchPromise;
    await waitFor(() =>
      expect(result.current.data.apps[2].name).toBe("App Page 3 r2"),
    );
    expect(result.current.data.apps.map((a) => a.id)).toEqual([
      "app-p1",
      "app-p2",
      "app-p3",
    ]);
  });
});
