import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import ToolCallsTab from "./ToolCallsTab";
import SiemExportDrawer from "./SiemExportDrawer";

// G2b (Dates A13/X-3): every event time on the Tool calls view is the ruled
// absolute time in a <time> whose title is the full timestamp, seconds only
// in the title. No locale string, no "ago".

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const local = (...args) => new Date(...args).toISOString();
const LIST_URL = "/agentcc/mcp/tool-calls/";

function routeGets(rows, deliveries = []) {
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
      return { data: { result: { mcp: DEMO_MCP } } };
    if (url === "/agentcc/gateways/gw-1/mcp-tools/")
      return { data: { result: [] } };
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === LIST_URL) return { data: { next: null, results: rows } };
    if (url === "/agentcc/siem/destinations/")
      return {
        data: {
          result: {
            can_manage: true,
            export_available: true,
            destinations: [],
          },
        },
      };
    if (url === "/agentcc/siem/deliveries/")
      return { data: { result: { deliveries } } };
    throw new Error(`unexpected GET ${url}`);
  });
}

beforeEach(() => {
  api.get.mockReset();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
});
afterEach(() => vi.useRealTimers());

describe("Tool calls times (G2b)", () => {
  it("shows the list's Time column as <time> in the ruled format", async () => {
    routeGets([
      demoToolCall({ started_at: local(2026, 10, 22, 6, 41, 36) }),
      demoToolCall({ id: 47, started_at: local(2026, 10, 20, 10, 0, 7) }),
    ]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    const rows = await screen.findAllByRole("row", {}, { timeout: 5000 });
    const cell = (row) => row.querySelector('[data-col="time"]');
    const today = cell(rows[0]).querySelector("time");
    expect(today).toHaveTextContent("06:41 AM");
    expect(today.getAttribute("title")).toMatch(/Nov 22, 2026, 06:41:36 AM/);
    const other = cell(rows[1]).querySelector("time");
    expect(other).toHaveTextContent("Nov 20, 10:00 AM");
    expect(other.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:07 AM/);
    // Seconds stay in the title.
    expect(cell(rows[0]).textContent).not.toMatch(/:36/);
  });

  it("shows the drawer's start time as <time> in the ruled format", async () => {
    routeGets([demoToolCall({ started_at: local(2026, 10, 20, 10, 0, 7) })]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByRole("row"));
    const drawer = await screen.findByRole("dialog");
    const time = within(drawer).getByText("Nov 20, 10:00 AM");
    expect(time.tagName).toBe("TIME");
    expect(time.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:07 AM/);
  });

  it("shows when an approval was decided as <time> in the ruled format", async () => {
    const call = demoToolCall({
      content_mode: "metadata",
      approval_id: "appr_1",
      outcomes: {
        attempts: [],
        approval: {
          approval_id: "appr_1",
          status: "approved",
          decided_at: local(2026, 10, 22, 7, 5, 34),
        },
        limits: { stopped_by: null, code: "", budget_scope: "" },
      },
    });
    routeGets([call]);
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByRole("row"));
    const drawer = await screen.findByRole("dialog");
    const time = within(drawer).getByText("07:05 AM");
    expect(time.tagName).toBe("TIME");
    expect(time.getAttribute("title")).toMatch(/Nov 22, 2026, 07:05:34 AM/);
  });

  it("shows a failed delivery's last attempt as <time> in the ruled format", async () => {
    routeGets(
      [],
      [
        {
          id: "0d7e3f52-1b4c-4e8a-9f60-7c2d5a9b1e33",
          destination_id: "d1",
          destination_name: "SOC webhook",
          stream: "audit_events",
          event_count: 3,
          status: "dead_letter",
          attempts: 6,
          max_attempts: 6,
          last_error: "HTTP 503",
          last_attempt_at: local(2026, 10, 20, 10, 0, 12),
          created_at: local(2026, 10, 20, 9, 0, 0),
        },
      ],
    );
    renderMcp(<SiemExportDrawer open onClose={() => {}} />);
    await waitFor(() =>
      expect(screen.getByText(/6 of 6 attempts/)).toBeInTheDocument(),
    );
    const time = screen.getByText("Nov 20, 10:00 AM");
    expect(time.tagName).toBe("TIME");
    expect(time.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:12 AM/);
  });
});
