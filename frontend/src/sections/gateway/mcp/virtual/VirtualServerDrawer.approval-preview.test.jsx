import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import VirtualServersTab from "./VirtualServersTab";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "http://localhost:28490/v1" },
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

// aws-knowledge was added from the catalog and never reviewed, so the
// gateway does not trust its hints; docs is marked trusted_annotations.
const MCP = {
  enabled: true,
  access: { default: "deny" },
  servers: {
    "aws-knowledge": {
      url: "https://knowledge-mcp.example.com/mcp",
      transport: "http",
    },
    docs: {
      url: "https://docs.example.com/mcp",
      transport: "http",
      trusted_annotations: true,
    },
  },
  virtual_servers: {
    research: {
      id: "vs_01JBCDEFGHJKMNPQRSTVWXYZ03",
      title: "Research",
      members: ["aws-knowledge", "docs"],
      approval: { require: "destructive", validity: "once", ttl_seconds: 300 },
    },
  },
};

const TOOLS = [
  {
    name: "aws-knowledge__aws___list_regions",
    server_id: "aws-knowledge",
    upstream_name: "aws___list_regions",
    annotations: { readOnlyHint: true, destructiveHint: false },
  },
  {
    name: "docs__search_docs",
    server_id: "docs",
    upstream_name: "search_docs",
    annotations: { readOnlyHint: true },
  },
  {
    name: "docs__update_page",
    server_id: "docs",
    upstream_name: "update_page",
    annotations: { readOnlyHint: false, destructiveHint: false },
  },
  {
    name: "docs__delete_page",
    server_id: "docs",
    upstream_name: "delete_page",
    annotations: { destructiveHint: true },
  },
];

const STATUS_ON = {
  enabled: true,
  tools: TOOLS.length,
  servers: [],
  features: { virtual_servers: true, approvals: true },
};

function serveTools(tools, mcp = MCP) {
  api.get.mockImplementation(async (url) => {
    if (url === "/agentcc/gateways/gw-1/config/") {
      return { data: { result: { mcp } } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-tools/") {
      return { data: { result: tools } };
    }
    if (url === "/agentcc/gateways/gw-1/mcp-status/") {
      return { data: { result: STATUS_ON } };
    }
    if (url === "/agentcc/api-keys/") return { data: { result: [] } };
    throw new Error(`unexpected GET ${url}`);
  });
}

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
  serveTools(TOOLS);
});

async function openResearch() {
  renderMcp(<VirtualServersTab gatewayId="gw-1" />);
  const cell = await screen.findByText("Research", {
    selector: '[role="gridcell"]',
  });
  fireEvent.click(cell.closest('[role="row"]'));
  return screen.findByRole("dialog");
}

const decisionOf = (preview, ref) =>
  preview.querySelector(`[data-tool="${ref}"]`)?.textContent.replace(ref, "");

describe("the virtual server drawer previews each tool's approval before save", () => {
  it("shows the gateway's decision for an unreviewed read, a trusted read and writes", async () => {
    const drawer = await openResearch();
    const preview = await within(drawer).findByTestId("approval-preview");

    expect(
      within(preview).getByText(
        "2 of 4 tool candidates will wait for approval",
      ),
    ).toBeInTheDocument();
    expect(decisionOf(preview, "aws-knowledge/aws___list_regions")).toBe(
      "Needs approval (read-only, unreviewed server)",
    );
    expect(decisionOf(preview, "docs/search_docs")).toBe(
      "No approval (read-only)",
    );
    expect(decisionOf(preview, "docs/update_page")).toBe(
      "No approval (not destructive)",
    );
    expect(decisionOf(preview, "docs/delete_page")).toBe(
      "Needs approval (destructive)",
    );
    expect(api.post).not.toHaveBeenCalled();
  });

  it("names the reads an unreviewed server holds, and says why", async () => {
    const drawer = await openResearch();

    expect(
      await within(drawer).findByTestId("approval-preview-reads"),
    ).toHaveTextContent(
      "Read-only tools on unreviewed servers will also wait for approval: aws-knowledge/aws___list_regions.",
    );
    expect(
      within(drawer).getByText(
        /Every tool on any other server waits for approval, read-only tools included\./,
      ),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByRole("combobox", { name: "Require approval" }),
    ).toHaveTextContent(
      "Destructive tools, and every tool on an unreviewed server",
    );
  });

  it("shows and keeps a stored write policy while another field is edited", async () => {
    const { research } = MCP.virtual_servers;
    serveTools(TOOLS, {
      ...MCP,
      virtual_servers: {
        research: {
          ...research,
          approval: { require: "write", validity: "once", ttl_seconds: 300 },
        },
      },
    });
    const drawer = await openResearch();
    const preview = await within(drawer).findByTestId("approval-preview");

    expect(
      within(drawer).getByRole("combobox", { name: "Require approval" }),
    ).toHaveTextContent(
      "Every tool that is not read-only, and every tool on an unreviewed server",
    );
    expect(decisionOf(preview, "docs/update_page")).toBe(
      "Needs approval (write)",
    );

    fireEvent.change(
      within(drawer).getByRole("textbox", {
        name: "Approval expiry (seconds)",
      }),
      { target: { value: "600" } },
    );
    expect(
      within(drawer).queryByText("Choose when approval is required."),
    ).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  });

  it("follows the policy being edited, before save", async () => {
    const drawer = await openResearch();
    await within(drawer).findByTestId("approval-preview");

    fireEvent.mouseDown(
      within(drawer).getByRole("combobox", { name: "Require approval" }),
    );
    fireEvent.click(
      await screen.findByRole("option", { name: "Selected tools" }),
    );
    fireEvent.change(
      within(drawer).getByRole("textbox", { name: "Approval tool patterns" }),
      { target: { value: "docs/update_*" } },
    );

    const preview = within(drawer).getByTestId("approval-preview");
    expect(
      within(preview).getByText(
        "1 of 4 tool candidates will wait for approval",
      ),
    ).toBeInTheDocument();
    expect(decisionOf(preview, "docs/update_page")).toBe("Needs approval");
    expect(decisionOf(preview, "aws-knowledge/aws___list_regions")).toBe(
      "No approval",
    );
    expect(within(drawer).queryByTestId("approval-preview-reads")).toBeNull();
    expect(api.post).not.toHaveBeenCalled();
  });
});

describe("the virtual server drawer with an empty tool list", () => {
  // The mcp-tools view answers an empty list when no tool can be listed for
  // the org's servers. The approval fields must say that no tool can be named
  // yet, not render nothing.
  it("says which tools will wait cannot be shown, instead of showing nothing", async () => {
    serveTools([]);
    const drawer = await openResearch();

    expect(
      await within(drawer).findByTestId("approval-preview-empty"),
    ).toHaveTextContent(
      "No tool candidate is listed for this virtual server, so which tools will wait for approval cannot be shown before save.",
    );
    expect(within(drawer).queryByTestId("approval-preview")).toBeNull();
    expect(within(drawer).queryByTestId("approval-preview-reads")).toBeNull();
    expect(
      within(drawer).getByText(
        /Every tool on any other server waits for approval, read-only tools included\./,
      ),
    ).toBeInTheDocument();
    expect(api.post).not.toHaveBeenCalled();
  });
});
