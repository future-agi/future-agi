import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp, DEMO_MCP, demoToolCall } from "../testing/renderMcp";
import { MCP_RUN_API } from "../api";
import ToolCallsTab from "./ToolCallsTab";
import { RUN_GUARD_ADMIN_ONLY } from "./runGuard";

// MCP > Tool calls shows a run's guard from displayed calls or the run filter.

vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const state = vi.hoisted(() => ({ level: 8, get: vi.fn(), post: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: state.get, post: state.post },
  };
});

const LIST_URL = "/agentcc/mcp/tool-calls/";
const RUN = "run-7";
const GUARD_URL = `/agentcc/mcp/runs/${RUN}/guard/`;
const RESUME_URL = `/agentcc/mcp/runs/${RUN}/resume/`;

const pausedGuard = {
  org_id: "org-1",
  run_id: RUN,
  stopped: false,
  stop_reason: "",
  calls: 10,
  max_calls: 10,
  on_breach: "pause",
  paused: true,
};

function routeGets() {
  state.get.mockImplementation(async (url, options = {}) => {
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
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    if (url === LIST_URL) {
      const runId = options.params?.run_id;
      return {
        data: {
          next: null,
          results: [demoToolCall({ agent_run_id: runId || RUN })],
        },
      };
    }
    if (url === GUARD_URL)
      return { data: { status: true, result: pausedGuard } };
    throw new Error(`unexpected GET ${url}`);
  });
}

const guardReads = () =>
  state.get.mock.calls.filter(([url]) => url.startsWith("/agentcc/mcp/runs/"));

beforeEach(() => {
  state.level = 8;
  state.get.mockReset();
  state.post.mockReset();
  routeGets();
});

describe("run guard paths", () => {
  it.each([
    ["team/review", "team%2Freview"],
    [".", "~."],
    ["..", "~.."],
  ])("preserves %s as a browser URL parameter", (runId, parameter) => {
    Object.entries(MCP_RUN_API).forEach(([action, buildPath]) => {
      expect(
        new URL(buildPath(runId), "https://dashboard.example").pathname,
      ).toBe(`/agentcc/mcp/runs/${parameter}/${action}/`);
    });
  });
});

describe("ToolCallsTab run guard", () => {
  it("does not read a guard before a run is selected", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findByText("1 call shown")).toBeInTheDocument();
    expect(
      screen.queryByRole("region", { name: "Run guard" }),
    ).not.toBeInTheDocument();
    expect(guardReads()).toHaveLength(0);
  });

  it("can select a run from the displayed tool calls without filtering the list", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    expect(await screen.findByText("1 call shown")).toBeInTheDocument();
    // The run picker sits with the rarer filters behind More filters.
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Run guard" }));
    fireEvent.click(await screen.findByRole("option", { name: RUN }));
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Resume run" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Stop run" })).toBeEnabled();
    expect(guardReads().map(([url]) => url)).toEqual([GUARD_URL]);
    const listParams = state.get.mock.calls
      .filter(([url]) => url === LIST_URL)
      .map(([, options]) => options.params);
    expect(listParams.every((params) => !params.run_id)).toBe(true);
  });

  it("the Run ID filter shows the run's guard and Resume calls the endpoint", async () => {
    state.post.mockResolvedValue({
      data: {
        status: true,
        result: { ...pausedGuard, calls: 0, paused: false },
      },
    });
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByText("1 call shown");
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Run ID" }), {
      target: { value: RUN },
    });
    expect(
      await screen.findByRole("region", { name: "Run guard" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(screen.getByText("10 of 10 tool calls used")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Resume run" }));
    await waitFor(() => expect(state.post).toHaveBeenCalledWith(RESUME_URL));
  });

  it("a link with ?run= opens the list on that run with its guard", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, { route: `/?run=${RUN}` });
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    const listParams = state.get.mock.calls
      .filter(([url]) => url === LIST_URL)
      .map(([, options]) => options.params);
    expect(listParams.every((params) => params.run_id === RUN)).toBe(true);
    expect(screen.getByRole("button", { name: "Stop run" })).toBeEnabled();
  });

  it("Refresh reads the shown run's guard again", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, { route: `/?run=${RUN}` });
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(guardReads()).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(guardReads()).toHaveLength(2));
    expect(guardReads().map(([url]) => url)).toEqual([GUARD_URL, GUARD_URL]);
  });

  it("a Member sees the run's actions disabled with the reason", async () => {
    state.level = 3;
    renderMcp(<ToolCallsTab gatewayId="gw-1" />, { route: `/?run=${RUN}` });
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Resume run" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Stop run" })).toBeDisabled();
    expect(screen.getByText(RUN_GUARD_ADMIN_ONLY)).toBeVisible();
  });

  it("reads the guard once the typed run id settles, not per keystroke", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByText("1 call shown");
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    const field = screen.getByRole("textbox", { name: "Run ID" });
    ["r", "ru", "run", "run-", RUN].forEach((value) =>
      fireEvent.change(field, { target: { value } }),
    );
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(guardReads().map(([url]) => url)).toEqual([GUARD_URL]);
  });

  it("a run id the gateway would refuse reads no guard", async () => {
    renderMcp(<ToolCallsTab gatewayId="gw-1" />);
    await screen.findByText("1 call shown");
    fireEvent.click(screen.getByRole("button", { name: "More filters" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Run ID" }), {
      target: { value: "run 7" },
    });
    await screen.findByText("1 call shown");
    expect(
      screen.queryByRole("region", { name: "Run guard" }),
    ).not.toBeInTheDocument();
    expect(guardReads()).toHaveLength(0);
  });
});
