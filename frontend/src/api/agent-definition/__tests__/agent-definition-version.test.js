import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  endpoints: {
    agentDefinitions: {
      versions: (id) => `/simulate/agent-definitions/${id}/versions/`,
    },
  },
}));

import { useAgentDefinitionVersions } from "../agent-definition-version";

const page = (status) => ({
  results: [{ id: "v1", preflight_status: status }],
  next: null,
  current_page: 1,
});

let client;
const read = (options) =>
  renderHook(
    () =>
      useAgentDefinitionVersions({
        selectedAgentId: "a1",
        staleTime: 30_000,
        ...options,
      }),
    {
      wrapper: ({ children }) =>
        React.createElement(QueryClientProvider, { client }, children),
    },
  );
const statusOf = ({ result }) =>
  result.current.data.pages[0].results[0].preflight_status;

beforeEach(() => {
  http.get.mockReset();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // What another page read a moment ago.
  client.setQueryData(["agent-definition-versions", "a1"], {
    pages: [page("pending")],
    pageParams: [1],
  });
  http.get.mockResolvedValue({ data: page("passed") });
});

describe("useAgentDefinitionVersions", () => {
  it("takes a list that was just read as it is", () => {
    const list = read();
    expect(statusOf(list)).toBe("pending");
    expect(http.get).not.toHaveBeenCalled();
  });

  it("reads it anew when it mounts, for a caller that asks for it", async () => {
    const list = read({ refetchOnMount: () => "always" });
    expect(statusOf(list)).toBe("pending");
    await waitFor(() => expect(statusOf(list)).toBe("passed"));
  });
});
