import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import { MCP_API } from "../api";
import OverviewTab from "./OverviewTab";

const ctx = vi.hoisted(() => ({ baseUrl: "" }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    hosted: false,
    gateway: { id: "gw-1", baseUrl: ctx.baseUrl },
  }),
}));

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const STATUS = {
  enabled: true,
  features: { tool_call_explorer: true, virtual_servers: true },
  sessions: 0,
  tools: 0,
  resources: 0,
  prompts: 0,
  servers: [],
};

beforeEach(() => {
  api.get.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/") {
      return { data: { result: { mcp: DEMO_MCP } } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-status/") {
      return { data: { result: STATUS } };
    }
    if (url === MCP_API.toolCalls) return { data: { next: null, results: [] } };
    throw new Error(`unexpected GET ${url}`);
  });
  vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("MCP Overview endpoints address", () => {
  it("shows the configured public gateway address whatever the page and port are", async () => {
    ctx.baseUrl = "https://gateway.example.com/v1";
    vi.stubGlobal(
      "location",
      new URL("http://localhost:3100/dashboard/gateway/mcp"),
    );
    const { container } = renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("https://gateway.example.com/mcp"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("https://gateway.example.com/mcp/v/support-desk"),
    ).toBeInTheDocument();
    expect(container.textContent).not.toContain(":28090");
    expect(container.textContent).not.toContain("localhost");
  });

  it("shows the published-port address on this page's host when the reported one is internal", async () => {
    ctx.baseUrl = "http://localhost:8090/v1";
    vi.stubGlobal(
      "location",
      new URL("http://localhost:3100/dashboard/gateway/mcp"),
    );
    const { container } = renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("http://localhost:28090/mcp"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("http://localhost:28090/mcp/v/support-desk"),
    ).toBeInTheDocument();
    expect(container.textContent).not.toContain(":8090");
  });

  it("follows the page's protocol and host name when the console is opened by IP over https", async () => {
    ctx.baseUrl = "http://localhost:8090/v1";
    vi.stubGlobal(
      "location",
      new URL("https://192.0.2.15:3100/dashboard/gateway/mcp"),
    );
    const { container } = renderMcp(<OverviewTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("https://192.0.2.15:28090/mcp"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("https://192.0.2.15:28090/mcp/v/support-desk"),
    ).toBeInTheDocument();
    expect(container.textContent).not.toContain(":8090");
  });
});
