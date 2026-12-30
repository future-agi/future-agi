/* eslint-disable react/prop-types */
import React from "react";
import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";

const h = vi.hoisted(() => ({
  scope: { org: "org-a", workspace: "ws-a" },
  axios: { get: vi.fn() },
}));
vi.mock("src/utils/axios", () => ({
  default: h.axios,
  endpoints: { develop: { runPrompt: { promptLabels: "/prompt-labels/" } } },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: h.scope.org }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: h.scope.workspace }),
}));

import { useGetPromptLabels } from "../prompt-labels";

it("shows only the current workspace's labels", async () => {
  h.axios.get.mockImplementation(async () => ({
    data: {
      next: null,
      results: [{ id: `${h.scope.org}/${h.scope.workspace}` }],
    },
  }));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result, rerender } = renderHook(() => useGetPromptLabels().data, {
    wrapper,
  });
  await waitFor(() => expect(result.current).toEqual([{ id: "org-a/ws-a" }]));

  h.scope = { org: "org-a", workspace: "ws-b" };
  rerender();
  expect(result.current).toBeUndefined();
  await waitFor(() => expect(result.current).toEqual([{ id: "org-a/ws-b" }]));

  h.scope = { org: "org-b", workspace: "ws-b" };
  rerender();
  expect(result.current).toBeUndefined();
  await waitFor(() => expect(result.current).toEqual([{ id: "org-b/ws-b" }]));
});
