import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { ConnectNewAgentContext } from "../connectNewAgent";
import { readyEnvironmentFrom } from "../readyEnvironments";
import ReadyEnvironmentPanel from "../starts/ReadyEnvironmentPanel";

const { fit } = vi.hoisted(() => ({ fit: vi.fn(() => ({})) }));
vi.mock("src/api/harness/releases", () => ({ useHarnessReleaseFit: fit }));
vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: ({ selectedAgentId }) => ({
    data: {
      pages: [
        {
          results:
            selectedAgentId === "persisted"
              ? [{ id: "active-version", is_active: true }]
              : [],
        },
      ],
    },
  }),
}));

it.each([
  ["chat", "text", "github"],
  ["voice", "voice", "vapi"],
])(
  "keeps the %s world open while connecting in Agents and fits the returned selection",
  async (channel, modality, source) => {
    const world = readyEnvironmentFrom({
      id: "release",
      name: "synthetic",
      tools: [],
      catalogue: { channel },
      suites: [
        { id: "selected-suite", name: "synthetic_base", scenario_count: 2 },
      ],
    });
    let results = [];
    const get = vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url !== endpoints.agentDefinitions.list)
        throw new Error("Unexpected request");
      return { data: { results, count: results.length } };
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    const requestConnect = vi.fn();
    try {
      render(
        <QueryClientProvider client={client}>
          <ConnectNewAgentContext.Provider
            value={{ samples: [], requestConnect }}
          >
            <ReadyEnvironmentPanel item={{ world, initialTab: "start" }} />
          </ConnectNewAgentContext.Provider>
        </QueryClientProvider>,
      );
      await screen.findByText(/^No (voice|chat) agents in Agents yet/);
      const link = screen.getByRole("link", { name: /connect.*agent/i });
      expect(link).toHaveAttribute("href", CONNECTED_AGENTS_PATH);
      expect(link).toHaveAttribute("target", "_blank");
      fireEvent.click(link);
      expect(requestConnect).not.toHaveBeenCalled();
      act(() => focusManager.setFocused(false));
      results = [
        {
          id: "persisted",
          agent_name: "New agent",
          agent_type: modality,
          source,
        },
      ];
      act(() => focusManager.setFocused(true));
      fireEvent.click(await screen.findByRole("radio", { name: "New agent" }));
      expect(fit).toHaveBeenLastCalledWith({
        suiteId: "selected-suite",
        agentVersionId: "active-version",
        pairing: null,
      });
    } finally {
      focusManager.setFocused(undefined);
      get.mockRestore();
      client.clear();
    }
  },
);
