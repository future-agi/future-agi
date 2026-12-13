import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp, DEMO_MCP } from "../testing/renderMcp";
import VirtualServersTab from "./VirtualServersTab";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

const gw = vi.hoisted(() => ({ baseUrl: "" }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    hosted: false,
    gateway: { id: "gw-1", baseUrl: gw.baseUrl },
  }),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});

const STATUS_ON = {
  enabled: true,
  tools: 2,
  servers: [
    { server_id: "crm-tools", healthy: true, tool_count: 1 },
    { server_id: "support-tools", healthy: true, tool_count: 1 },
  ],
  features: { virtual_servers: true },
};

const TOOLS = [
  {
    name: "crm-tools__find_account",
    server_id: "crm-tools",
    upstream_name: "find_account",
  },
  {
    name: "support-tools__create_ticket",
    server_id: "support-tools",
    upstream_name: "create_ticket",
  },
];

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/") {
      return { data: { result: { mcp: DEMO_MCP } } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-tools/") {
      return { data: { result: TOOLS } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-status/") {
      return { data: { result: STATUS_ON } };
    }
    if (url === "/agentcc/api-keys/") {
      return {
        data: {
          result: [{ gateway_key_id: "key_5bed", name: "support-bot" }],
        },
      };
    }
    throw new Error(`unexpected GET ${url}`);
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function stubBrowser() {
  vi.stubGlobal("location", new URL("http://localhost:3100/dashboard/gateway"));
  vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
}

describe("VirtualServersTab gateway address", () => {
  it("shows a configured public gateway address as it is in the row and the default line", async () => {
    gw.baseUrl = "https://gateway.example.com/v1";
    stubBrowser();
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    const row = await screen.findByRole("row");
    expect(row.querySelector('[data-col="endpoint"]')).toHaveTextContent(
      "https://gateway.example.com/mcp/v/support-desk",
    );
    expect(
      await screen.findByText(
        /A client of https:\/\/gateway\.example\.com\/mcp gets/,
      ),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(":8090");
    expect(document.body.textContent).not.toContain(":28090");
  });

  it("shows the published-port address for a reported loopback address in the row and the default line", async () => {
    gw.baseUrl = "http://localhost:8090/v1";
    stubBrowser();
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    const row = await screen.findByRole("row");
    expect(row.querySelector('[data-col="endpoint"]')).toHaveTextContent(
      "http://localhost:28090/mcp/v/support-desk",
    );
    expect(
      await screen.findByText(/A client of http:\/\/localhost:28090\/mcp gets/),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(":8090");
  });

  it("previews the published-port address in the drawer of an existing virtual server", async () => {
    gw.baseUrl = "http://localhost:8090/v1";
    stubBrowser();
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    fireEvent.click(await screen.findByRole("row"));
    const drawer = await screen.findByRole("dialog");
    expect(
      await within(drawer).findByText(
        "http://localhost:28090/mcp/v/support-desk",
      ),
    ).toBeInTheDocument();
    expect(drawer.innerHTML).not.toContain(":8090/");
  });

  it("previews the published-port address in the drawer for a new virtual server slug", async () => {
    gw.baseUrl = "http://localhost:8090/v1";
    stubBrowser();
    renderMcp(<VirtualServersTab gatewayId="gw-1" />);
    await screen.findByRole("row");
    fireEvent.click(
      await screen.findByRole("button", { name: /new virtual server/i }),
    );
    const drawer = await screen.findByRole("dialog");
    fireEvent.change(within(drawer).getByLabelText(/slug/i), {
      target: { value: "field-ops" },
    });
    expect(
      await within(drawer).findByText("http://localhost:28090/mcp/v/field-ops"),
    ).toBeInTheDocument();
    expect(drawer.innerHTML).not.toContain(":8090/");
  });
});
