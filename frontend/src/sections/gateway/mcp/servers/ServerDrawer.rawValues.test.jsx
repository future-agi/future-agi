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

const rowWith = (config, live = {}, vault = []) =>
  serverRows(
    { servers: { issues: { url: "http://mcp.example.test/mcp", ...config } } },
    {
      servers: [
        {
          server_id: "issues",
          healthy: true,
          tool_count: 1,
          era: "e1",
          ...live,
        },
      ],
    },
    vault,
  )[0];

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

function mount(target) {
  renderMcp(
    <ServerDrawer
      row={target}
      gatewayId="default"
      onClose={() => {}}
      onEdit={() => {}}
      tools={[]}
    />,
  );
}

function value(label) {
  const term = [...document.querySelectorAll("dt")].find(
    (dt) => dt.textContent === label,
  );
  return term ? term.nextElementSibling.textContent : null;
}

// A6: the server drawer says what a value means in words. The gateway's
// protocol code ("e1") is not content, and a stored credential is not
// described as "(stored)" twice.
describe("ServerDrawer values in words (A6)", () => {
  it("keeps the protocol code off the drawer", () => {
    mount(rowWith({}));
    expect(row.id).toBe("issues");
    expect(value("Protocol")).toBeNull();
    expect(screen.queryByText("e1")).toBeNull();
  });

  it("names a stored credential once", () => {
    mount(
      rowWith({
        credential: {
          mode: "shared",
          credential_id: "cred_1",
          state: "active",
        },
      }),
    );
    expect(value("Authentication")).toBe("Stored credential");
    expect(screen.queryByText(/\(stored\)/)).toBeNull();
  });

  it("says which header a key is sent in", () => {
    mount(
      rowWith(
        {
          credential: {
            mode: "shared",
            credential_id: "cred_1",
            state: "active",
          },
        },
        {},
        [{ id: "cred_1", kind: "api_key", header_name: "X-Api-Key" }],
      ),
    );
    expect(value("Authentication")).toBe("API key, sent in X-Api-Key");
  });

  it("says when the credential needs attention", () => {
    mount(
      rowWith({
        credential: {
          mode: "shared",
          credential_id: "cred_1",
          state: "revoked",
        },
      }),
    );
    expect(value("Authentication")).toBe("Stored credential, revoked");
  });
});

it.each([
  [{}, "290 seconds"],
  [{ timeout_ms: 90000 }, "90 seconds"],
])("says how long one call may take with %j", (config, words) => {
  mount(rowWith(config));
  expect(value("Time limit for one call")).toBe(words);
});
