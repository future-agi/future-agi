/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";

const h = vi.hoisted(() => ({
  scope: { org: "org-a", workspace: "ws-a" },
  axios: { get: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/utils/axios", () => ({
  default: h.axios,
  endpoints: {
    persona: { list: "/personas/", delete: (id) => `/personas/${id}/` },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: h.scope.org }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: h.scope.workspace }),
}));

import {
  useBulkDeletePersonas,
  useGetPersonas,
  useGetPersonasPaginated,
} from "../persona";

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

// Each reads its list the way its screens do and returns the persona ids.
const LISTS = [
  [
    "useGetPersonas",
    () => (useGetPersonas("", "custom").personas ?? []).map((p) => p.id),
  ],
  [
    "useGetPersonasPaginated",
    () => {
      const { data } = useGetPersonasPaginated({ type: "custom" });
      return (data?.results ?? []).map((p) => p.id);
    },
  ],
];

beforeEach(() => {
  h.scope = { org: "org-a", workspace: "ws-a" };
  h.axios.delete.mockReset().mockResolvedValue({});
  h.axios.get.mockReset().mockImplementation(async () => ({
    data: {
      result: {
        count: 1,
        next: null,
        results: [{ id: `${h.scope.org}/${h.scope.workspace}` }],
      },
    },
  }));
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

describe.each(LISTS)("%s", (_name, useIds) => {
  it("shows only the current workspace's personas", async () => {
    const { result, rerender } = renderHook(useIds, { wrapper });
    await waitFor(() => expect(result.current).toEqual(["org-a/ws-a"]));

    h.scope = { org: "org-a", workspace: "ws-b" };
    rerender();
    expect(result.current).toEqual([]);
    await waitFor(() => expect(result.current).toEqual(["org-a/ws-b"]));

    h.scope = { org: "org-b", workspace: "ws-b" };
    rerender();
    expect(result.current).toEqual([]);
    await waitFor(() => expect(result.current).toEqual(["org-b/ws-b"]));
  });

  it("reads the list again after a persona is deleted", async () => {
    const { result } = renderHook(
      () => ({ ids: useIds(), remove: useBulkDeletePersonas() }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.ids).toEqual(["org-a/ws-a"]));
    expect(h.axios.get).toHaveBeenCalledTimes(1);

    await act(() => result.current.remove.mutateAsync(["org-a/ws-a"]));

    await waitFor(() => expect(h.axios.get).toHaveBeenCalledTimes(2));
  });
});
