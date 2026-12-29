// Fail-closed permission defaults and missing-endpoint guards (OME-1855).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  endpoints: { develop: {} },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => h.get(...args),
    put: (...args) => h.put(...args),
    post: (...args) => h.post(...args),
  },
  get endpoints() {
    return h.endpoints;
  },
}));

const {
  useAuditInfinite,
  useAuditQuery,
  useRequestDatasetAccess,
  useSharingPolicyQuery,
  useUpdateDatasetAccess,
  useUpdateSharingPolicy,
} = await import("src/api/develop/dataset-access");
const { default: useDatasetAccess } = await import("../useDatasetAccess");

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(() => {
  h.get.mockReset();
  h.put.mockReset();
  h.post.mockReset();
  h.endpoints = { develop: {} };
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("useDatasetAccess fail-closed & missing-endpoint guards (OME-1855)", () => {
  it("defaults permissions to false and status='unavailable' with zero axios calls when access endpoint is absent", async () => {
    const { result } = renderHook(() => useDatasetAccess("ds-1"), { wrapper });

    expect(result.current.can).toEqual({
      view: false,
      download: false,
      edit: false,
      run: false,
      manage: false,
    });
    expect(result.current.status).toBe("unavailable");
    expect(result.current.unavailable).toBe(true);
    expect(h.get).not.toHaveBeenCalled();
  });

  it("exposes server permissions and status='ready' when the endpoint is configured and returns a view", async () => {
    h.endpoints = {
      develop: {
        datasetAccess: (id) => `/model-hub/datasets/${id}/access/`,
      },
    };
    h.get.mockResolvedValueOnce({
      data: {
        me: {
          perms: { view: true, download: true, edit: false, run: false, manage: false },
          via: "grant",
          level: "view_download",
        },
        ask: [],
      },
    });

    const { result } = renderHook(() => useDatasetAccess("ds-1"), { wrapper });

    await waitFor(() => expect(result.current.status).toBe("ready"));
    expect(result.current.unavailable).toBe(false);
    expect(result.current.can).toEqual({
      view: true,
      download: true,
      edit: false,
      run: false,
      manage: false,
    });
  });

  it("never fires requests when endpoints are missing even if caller passes enabled: true", async () => {
    renderHook(
      () => useAuditInfinite({ scope: "dataset:ds-1" }, { enabled: true }),
      { wrapper },
    );
    renderHook(
      () => useAuditQuery({ scope: "dataset:ds-1" }, { enabled: true }),
      { wrapper },
    );
    renderHook(() => useSharingPolicyQuery("ws-1", { enabled: true }), {
      wrapper,
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(h.get).not.toHaveBeenCalled();
  });

  it("mutations reject before calling axios when endpoint URL or ID is missing", async () => {
    const { result: upd } = renderHook(() => useUpdateDatasetAccess("ds-1"), {
      wrapper,
    });
    const { result: req } = renderHook(() => useRequestDatasetAccess("ds-1"), {
      wrapper,
    });
    const { result: pol } = renderHook(() => useUpdateSharingPolicy("ws-1"), {
      wrapper,
    });

    await expect(
      upd.current.mutateAsync({ workspace_level: "view" }),
    ).rejects.toThrow(/not configured/i);
    await expect(req.current.mutateAsync("view")).rejects.toThrow(
      /not configured/i,
    );
    await expect(
      pol.current.mutateAsync({ public_links: false }),
    ).rejects.toThrow(/not configured/i);

    expect(h.put).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
  });
});
