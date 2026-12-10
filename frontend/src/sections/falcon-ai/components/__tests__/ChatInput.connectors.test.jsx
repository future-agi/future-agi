import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, userEvent, fireEvent } from "src/utils/test-utils";
import ChatInput from "../ChatInput";
import { fetchConnectors } from "../../hooks/useFalconAPI";
import useFalconStore from "../../store/useFalconStore";

const mockPush = vi.fn();
const mockGet = vi.fn();

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: mockPush }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("../ContextSelector", () => ({
  default: () => null,
}));

vi.mock("../SlashCommandPicker", () => ({
  default: () => null,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    gateway: {
      connectorCatalog: "/agentcc/connectors/catalog/",
      orgConfig: { active: "/agentcc/org-configs/active/" },
    },
    falconAI: {
      connectors: "/falcon-ai/connectors/",
    },
  },
}));

describe("OME-1464 Falcon chat connectors navigation and Gateway records", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useFalconStore.setState({
      isStreaming: false,
      connectors: [
        {
          id: "gw-unique-server",
          name: "Gateway Unique Connector",
          is_active: true,
          is_verified: true,
          source: "gateway",
        },
      ],
      attachedFiles: [],
    });
  });

  it("fetchConnectors merges connected Gateway catalog apps, custom Gateway MCP servers, and legacy Falcon records", async () => {
    mockGet.mockImplementation((url) => {
      if (url === "/agentcc/connectors/catalog/") {
        return Promise.resolve({
          data: {
            results: [
              {
                id: "linear",
                name: "Linear",
                connected: true,
                servers: [{ server_id: "linear-srv", connected: true }],
              },
            ],
          },
        });
      }
      if (url === "/agentcc/org-configs/active/") {
        return Promise.resolve({
          data: {
            result: {
              config: {
                mcp: {
                  servers: {
                    "linear-srv": { name: "Linear" },
                    "custom-gw-only": { name: "Custom Gateway MCP" },
                  },
                },
              },
            },
          },
        });
      }
      if (url === "/falcon-ai/connectors/") {
        return Promise.resolve({
          data: {
            results: [
              {
                id: "legacy-falcon-1",
                name: "Legacy Falcon MCP",
                is_active: true,
                is_verified: true,
              },
              {
                id: "dup-linear",
                name: "Linear",
                is_active: true,
                is_verified: true,
              },
            ],
          },
        });
      }
      return Promise.resolve({ data: { results: [] } });
    });

    const res = await fetchConnectors();
    expect(res.status).toBe(true);
    expect(res.results.map((c) => c.name)).toEqual([
      "Linear",
      "Custom Gateway MCP",
      "Legacy Falcon MCP",
    ]);
    expect(res.results[0]).toMatchObject({
      id: "linear-srv",
      source: "gateway",
    });
    expect(res.results[1]).toMatchObject({
      id: "custom-gw-only",
      source: "gateway",
    });
    expect(res.results[2]).toMatchObject({ id: "legacy-falcon-1" });
  });

  it("shows Gateway connectors in + menu and navigates Manage connectors to /dashboard/gateway/connectors", async () => {
    render(<ChatInput onSend={vi.fn()} onStop={vi.fn()} />);

    await userEvent.click(screen.getByTitle("More"));
    const connectorsItem = await screen.findByText("Connectors");
    fireEvent.mouseEnter(connectorsItem);

    expect(
      await screen.findByText("Gateway Unique Connector"),
    ).toBeInTheDocument();
    await userEvent.click(await screen.findByText("Manage connectors"));
    expect(mockPush).toHaveBeenCalledWith("/dashboard/gateway/connectors");
  });
});
