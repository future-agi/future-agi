import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { fetchAllConnectedAgents } from "src/api/agents/connectedAgents";
import AgentPicker, { useWorldAgents } from "../AgentPicker";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    agentDefinitions: { list: "/simulate/agent-definitions/" },
  },
}));

vi.mock("../../connectNewAgent", () => ({
  useConnectNewAgent: () => null,
}));

function makeAgent(index, overrides = {}) {
  return {
    id: `agent-${index}`,
    agent_name: `Support Agent ${index}`,
    agent_type: "text",
    agent_kind: "code",
    source: "user",
    ...overrides,
  };
}

function PickerHarness({ modality = "text" }) {
  const { agents, isLoading } = useWorldAgents(modality, {
    persistedOnly: true,
  });
  return (
    <AgentPicker
      agents={agents}
      isLoading={isLoading}
      value={null}
      onChange={() => {}}
      modality={modality}
    />
  );
}

describe("AgentPicker pagination beyond 100 agents", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("fetchAllConnectedAgents pages through all pages and deduplicates by id", async () => {
    const page1 = Array.from({ length: 100 }, (_, i) => makeAgent(i + 1));
    const page2 = [makeAgent(100), makeAgent(101), makeAgent(102)];

    axios.get
      .mockResolvedValueOnce({
        data: { count: 102, next: "/simulate/agent-definitions/?page=2", results: page1 },
      })
      .mockResolvedValueOnce({
        data: { count: 102, next: null, results: page2 },
      });

    const result = await fetchAllConnectedAgents({ pageSize: 100 });

    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get.mock.calls[0][1].params).toMatchObject({ page: 1, limit: 100 });
    expect(axios.get.mock.calls[1][1].params).toMatchObject({ page: 2, limit: 100 });
    expect(result.count).toBe(102);
    expect(result.results).toHaveLength(102);
    expect(result.results.at(-1).id).toBe("agent-102");
  });

  it("useWorldAgents surfaces agents from pages beyond the first 100", async () => {
    const page1 = Array.from({ length: 100 }, (_, i) => makeAgent(i + 1));
    const page2 = [
      makeAgent(101, { agent_name: "Page Two Agent 101" }),
      makeAgent(102, { agent_name: "Public Benchmark", source: "public_benchmark" }),
    ];

    axios.get
      .mockResolvedValueOnce({
        data: { count: 102, next: "/simulate/agent-definitions/?page=2", results: page1 },
      })
      .mockResolvedValueOnce({
        data: { count: 102, next: null, results: page2 },
      });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <PickerHarness modality="text" />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(screen.getByText("Page Two Agent 101")).toBeTruthy();
    });
    expect(screen.queryByText("Public Benchmark")).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(2);
  });
});
