import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import {
  useAgentTestAnalytics,
  useAllAgentDefinitions,
} from "../agentDefinitions";
import { useCreateAgentDefinitionVersion } from "../agent-definition-version";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get: vi.fn(), post: vi.fn() },
}));

const urls = endpoints.agentDefinitions;
const get = vi.mocked(axios.get);

function createWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  };
}

beforeEach(() => {
  get.mockReset();
  vi.mocked(axios.post).mockReset();
});

describe("useAgentTestAnalytics", () => {
  it("keeps each agent's numbers apart", async () => {
    get.mockImplementation(async (url) => ({ data: { result: [url] } }));
    const { result, rerender } = renderHook(
      ({ agent }) => useAgentTestAnalytics(agent, "v1"),
      { initialProps: { agent: "agent-a" }, wrapper: createWrapper() },
    );
    await waitFor(() =>
      expect(result.current.data).toEqual([
        urls.getTestAnalytics("agent-a", "v1"),
      ]),
    );

    rerender({ agent: "agent-b" });

    expect(result.current.data).toBeUndefined();
    await waitFor(() =>
      expect(result.current.data).toEqual([
        urls.getTestAnalytics("agent-b", "v1"),
      ]),
    );
  });
});

describe("useAllAgentDefinitions", () => {
  it("reads every page, and again once a version is created", async () => {
    get.mockImplementation(async (_url, config) => {
      const { page } = config?.params as { page: number };
      return { data: { total_pages: 2, results: [{ id: `agent-${page}` }] } };
    });
    vi.mocked(axios.post).mockResolvedValue({ data: {} });
    const { result } = renderHook(
      () => ({
        agents: useAllAgentDefinitions(),
        create: useCreateAgentDefinitionVersion({ agentDefinitionId: "a" }),
      }),
      { wrapper: createWrapper() },
    );
    await waitFor(() =>
      expect(result.current.agents.data?.map(({ id }) => id)).toEqual([
        "agent-1",
        "agent-2",
      ]),
    );
    expect(get).toHaveBeenCalledTimes(2);

    await result.current.create.mutateAsync();

    await waitFor(() => expect(get).toHaveBeenCalledTimes(4));
  });
});
