import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";

vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const api = vi.hoisted(() => ({ get: vi.fn() }));
const snackbar = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: snackbar,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const LIST_URL = "/agentcc/mcp/tool-calls/";
const NAMED_ID = "key_named0000000000000000001";
const UNNAMED_ID = "key_unnamed00000000000000002";

function routeGets(rows) {
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/mcp-status/")
      return {
        data: {
          result: {
            enabled: true,
            features: { tool_call_explorer: true, tool_call_download: true },
          },
        },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return {
        data: { result: { mcp: { ...DEMO_MCP, virtual_servers: {} } } },
      };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/")
      return {
        data: {
          result: [
            { gateway_key_id: NAMED_ID, name: "Support bot" },
            { gateway_key_id: UNNAMED_ID },
          ],
        },
      };
    if (url === LIST_URL) return { data: { next: null, results: rows } };
    if (url === "/agentcc/siem/destinations/")
      return {
        data: { result: { export_available: false, destinations: [] } },
      };
    if (url === "/agentcc/siem/deliveries/")
      return { data: { result: { deliveries: [] } } };
    throw new Error(`unexpected GET ${url}`);
  });
}

const ROWS = [
  demoToolCall({ id: 1, api_key_id: NAMED_ID, principal_kind: "key" }),
  demoToolCall({ id: 2, api_key_id: UNNAMED_ID, principal_kind: "key" }),
  demoToolCall({ id: 3, api_key_id: "", principal_kind: "oauth" }),
  demoToolCall({ id: 4, api_key_id: "", principal_kind: "runtime" }),
  demoToolCall({ id: 5, api_key_id: "", principal_kind: "mystery_kind" }),
];

const keyCell = (container, index) =>
  container.querySelectorAll('[data-col="key"]')[index];

let writeText;
beforeEach(() => {
  api.get.mockReset();
  snackbar.mockReset();
  writeText = vi.fn(() => Promise.resolve());
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
});

// A17: the Key cell is a human label, never the raw caller kind; A6: the key
// id sits behind Copy key reference.
describe("Tool calls Key column (r7, A17/A6)", () => {
  it("labels unnamed keys and other callers in words, never the raw kind", async () => {
    routeGets(ROWS);
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByText("Support bot", {}, { timeout: 5000 });
    expect(keyCell(container, 0).textContent).toContain("Support bot");
    expect(keyCell(container, 1).textContent).toContain("Unnamed key");
    expect(keyCell(container, 2).textContent).toContain("OAuth sign-in");
    expect(keyCell(container, 3).textContent).toContain("Agent runtime");
    expect(keyCell(container, 4).textContent).toContain("Other caller");
    for (let i = 0; i < 5; i += 1) {
      const text = keyCell(container, i).textContent;
      expect(["key", "oauth", "runtime", "mystery_kind"]).not.toContain(text);
      expect(text).not.toContain("mystery_kind");
      expect(text).not.toContain(NAMED_ID);
      expect(text).not.toContain(UNNAMED_ID);
    }
  });

  it("puts the key id behind Copy key reference without opening the call", async () => {
    routeGets(ROWS);
    const { container } = renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByText("Unnamed key", {}, { timeout: 5000 });
    const copy = within(keyCell(container, 1)).getByRole("button", {
      name: "Copy key reference",
    });
    fireEvent.click(copy);
    expect(writeText).toHaveBeenCalledWith(UNNAMED_ID);
    await waitFor(() =>
      expect(snackbar).toHaveBeenCalledWith("Reference copied", {
        variant: "success",
      }),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    // A caller without a key has no key id to copy.
    expect(
      within(keyCell(container, 2)).queryByRole("button", {
        name: "Copy key reference",
      }),
    ).toBeNull();
  });

  it("names the caller in words in the call detail", async () => {
    routeGets([ROWS[1]]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const rows = await screen.findAllByRole("row", {}, { timeout: 5000 });
    fireEvent.click(rows[rows.length - 1]);
    await screen.findByText("Caller");
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("API key")).toBeInTheDocument();
    expect(within(dialog).getByText("Unnamed key")).toBeInTheDocument();
    expect(within(dialog).queryByText("key")).toBeNull();
  });
});
