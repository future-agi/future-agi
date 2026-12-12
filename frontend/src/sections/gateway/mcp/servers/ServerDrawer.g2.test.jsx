import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp } from "../testing/renderMcp";
import { serverRows } from "./catalog";
import ServerDrawer from "./ServerDrawer";

vi.mock("./ServedToolsPanel", () => ({ default: () => null }));
const local = (...args) => new Date(...args).toISOString();
const calls = vi.hoisted(() => ({ results: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPResources: () => ({ data: [] }),
  useMCPPrompts: () => ({ data: [] }),
  useRemoveMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({
  useMCPToolCalls: () => ({
    data: { pages: [{ next: null, results: calls.results }] },
    isLoading: false,
  }),
}));
vi.mock("../hooks/useMCPToolCallFeatures", () => ({
  useMCPToolCallFeatures: () => ({ explorer: true }),
}));
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ credentialVault: false, shown: {}, off: {} }),
}));

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
  calls.results = [
    {
      id: "c1",
      tool_name: "issues__echo",
      server_id: "issues",
      outcome: "success",
      latency_ms: 12,
      started_at: local(2026, 10, 20, 10, 0, 0),
    },
  ];
});
afterEach(() => vi.useRealTimers());

const [row] = serverRows(
  { servers: { issues: { url: "http://mcp.example.test/mcp" } } },
  {
    servers: [
      {
        server_id: "issues",
        healthy: true,
        tool_count: 1,
        last_refreshed_at: local(2026, 10, 22, 6, 41, 0),
      },
    ],
  },
  [],
);

describe("ServerDrawer dates (G2)", () => {
  it("shows the tool list refresh as <time> in the ruled format", () => {
    renderMcp(
      <ServerDrawer
        row={row}
        gatewayId="default"
        onClose={() => {}}
        onEdit={() => {}}
        tools={[]}
      />,
    );
    const time = screen.getByText("06:41 AM");
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("title");
  });

  it("shows a recent call's start as <time>, not a raw or locale string", () => {
    renderMcp(
      <ServerDrawer
        row={row}
        gatewayId="default"
        onClose={() => {}}
        onEdit={() => {}}
        tools={[]}
      />,
    );
    const time = screen.getByText("Nov 20, 10:00 AM");
    expect(time.tagName).toBe("TIME");
  });
});
