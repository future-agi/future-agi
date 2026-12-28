import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import axios from "src/utils/axios";
import { renderMcp } from "../../mcp/testing/renderMcp";
import {
  CATALOG_PARITY_STATS,
  MCP_REMOTE_CONNECTORS,
  PARITY_APP_TOOLS,
} from "../parity-tools-catalog.generated";
import { getToolRouterStats, routeCatalogTools } from "../tool-router-client";
import ToolRouterDrawer from "./ToolRouterDrawer";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
  endpoints: {
    gateway: {
      mcpTools: (id) => `/agentcc/gateways/${id}/mcp-tools/`,
    },
  },
}));

const store = vi.hoisted(() => ({ missing: false }));
vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({
    approvalStoreMissing: store.missing,
    catalog: true,
    credentialVault: true,
    virtualServers: true,
    shown: { catalog: true, credentialVault: true, virtualServers: true },
    off: { catalog: false, credentialVault: false, virtualServers: false },
  }),
}));

// Save waits until the page knows which bundles are saved already.
const saveButton = async () => {
  await waitFor(() =>
    expect(screen.getByTestId("save-virtual-mcp-bundle")).toBeEnabled(),
  );
  return screen.getByTestId("save-virtual-mcp-bundle");
};

beforeEach(() => {
  axios.get.mockReset();
  axios.get.mockResolvedValue({ data: { result: [] } });
  axios.post.mockReset();
});

describe("Dynamic BM25-IDF Tool Router & Virtual MCP Bundle Builder", () => {
  it("computes honest dynamic catalog stats without verified claims and excludes unserved REST + unreachable hosts", () => {
    expect(CATALOG_PARITY_STATS.listedConnectorCount).toBe(2404);
    expect(CATALOG_PARITY_STATS.catalogProviderCount).toBe(2469);
    expect(CATALOG_PARITY_STATS.verifiedConnectorCount).toBe(0);
    expect(CATALOG_PARITY_STATS.catalogInlineToolCount).toBe(25480);
    expect(CATALOG_PARITY_STATS.toolCount).toBe(25480);
    expect(Object.keys(PARITY_APP_TOOLS).length).toBe(1532);
    expect(Object.keys(MCP_REMOTE_CONNECTORS).length).toBe(872);

    const stats = getToolRouterStats();
    expect(stats.verifiedConnectorCount).toBe(0);
    expect(stats.unservedRestConnectorCount).toBe(80);
    expect(stats.catalogInlineToolCount).toBe(25480);
    expect(stats.excludedConnectorCount).toBeGreaterThan(450);
    expect(stats.connectorCount + stats.excludedConnectorCount).toBe(
      stats.catalogListedConnectorCount,
    );
    // Every parity tool is either indexed or excluded. Connectors whose
    // upstream host is recorded dead in dead-hosts.json are excluded, so the
    // routable set is a strict subset of the catalog's inline tools.
    expect(stats.toolCount + stats.excludedToolCount).toBe(
      CATALOG_PARITY_STATS.indexedSchemaToolCount,
    );
    expect(stats.toolCount).toBeGreaterThan(0);
    expect(stats.toolCount).toBeLessThan(stats.catalogInlineToolCount);

    // Honest mcp-remote servers never have fabricated REST tools
    expect(Object.hasOwn(PARITY_APP_TOOLS, "bannerbear")).toBe(false);
    expect(MCP_REMOTE_CONNECTORS.bannerbear.mcpEndpoint).toBe(
      "https://mcp.bannerbear.com",
    );

    // Real REST-served apps route accurately (Brave Search, Okta, Jira)
    const res = routeCatalogTools("search the web with brave", { topK: 5 });
    expect(res.matches[0].fullName).toBe("brave-search__web_search");
    expect(res.verifiedConnectorCount).toBe(0);
    expect(res.unservedRestConnectorCount).toBe(80);
    expect(res.toolCount).toBe(stats.toolCount);
    expect(
      res.matches.some(
        (m) => m.connector === "bannerbear" || m.connector === "baseten",
      ),
    ).toBe(false);
    expect(res.tokenReductionPct).toBe(
      Number(((1 - res.matches.length / stats.toolCount) * 100).toFixed(2)),
    );
    expect(res.tokenReductionPct).toBeGreaterThanOrEqual(99);

    // Tenant-specific REST apps with host_selector (Okta, Jira, Akeneo) are now reachable
    const oktaRes = routeCatalogTools("list okta users", { topK: 5 });
    expect(oktaRes.matches.some((m) => m.connector === "okta")).toBe(true);
    const jiraRes = routeCatalogTools("get jira myself", { topK: 5 });
    expect(jiraRes.matches.some((m) => m.connector === "jira")).toBe(true);
    const akeneoRes = routeCatalogTools("akeneo products", { topK: 5 });
    expect(akeneoRes.matches.some((m) => m.connector === "akeneo")).toBe(true);

    // Dead hosts (dead-hosts.json) AND the 80 unserved vendor_mcp-only apps are excluded from REST routing
    for (const [query, blocked] of [
      ["marketo leads programs", "marketo"],
      ["clarifai inference", "clarifai"],
      ["create a GitHub pull request", "github"],
      ["issue a Stripe payment refund", "stripe"],
      ["post a message to a Slack channel", "slack"],
    ]) {
      const blockedRes = routeCatalogTools(query, { topK: 10 });
      expect(blockedRes.matches.some((m) => m.connector === blocked)).toBe(false);
    }
  });

  it("persists Virtual MCP bundles to /agentcc/connectors/virtual-bundles/ and binds config to returned /mcp/v/<slug>", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    axios.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          slug: "ops-bundle-srv",
          virtual_server_id: "vs-ops-bundle",
          endpoint_path: "/mcp/v/ops-bundle-srv",
          members: ["aws-s3", "aws-lambda"],
          mode: "search",
          require_approval_for_write: true,
          version: 4,
          gateway_synced: true,
        },
      },
    });
    const onSelectApp = vi.fn();
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        onSelectApp={onSelectApp}
        gatewayId="gw-1"
        baseUrl="https://gw.example.com/v1"
        apps={[
          {
            id: "aws-s3",
            name: "AWS S3",
            servers: [{ server_id: "aws-s3", catalog_ref: "aws-s3/futureagi-rest@1.0.0", connected: true }],
            providers: [{ id: "futureagi-rest", tier: "listed", tools: [{ name: "list_buckets" }] }],
          },
          {
            id: "aws-lambda",
            name: "AWS Lambda",
            servers: [{ server_id: "aws-lambda", catalog_ref: "aws-lambda/futureagi-rest@1.0.0", connected: true }],
            providers: [{ id: "futureagi-rest", tier: "listed", tools: [{ name: "invoke_function" }] }],
          },
        ]}
      />,
    );
    const drawer = screen.getByTestId("tool-router-drawer");
    expect(drawer).toBeInTheDocument();
    expect(drawer).not.toHaveTextContent(/verified REST\/GraphQL connectors/i);
    expect(drawer).not.toHaveTextContent(/27,033/);
    expect(drawer).toHaveTextContent(/catalog-listed/i);
    expect(screen.getByTestId("tool-router-metrics")).toHaveTextContent("Est. context saved");
    expect(screen.getByTestId("tool-router-metrics")).toHaveTextContent("~99.");

    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );

    // Must never offer plain /mcp; copy is disabled until saved to backend.
    const configPre = screen.getByTestId("virtual-mcp-config");
    expect(configPre).toHaveTextContent("https://gw.example.com/mcp/v/enterprise-agent-bundle");
    expect(configPre).not.toHaveTextContent('"https://gw.example.com/mcp"');
    expect(screen.getByTestId("copy-virtual-mcp-config")).toBeDisabled();
    expect(screen.getByTestId("virtual-mcp-unsaved-banner")).toBeInTheDocument();

    // Change bundle name to "Ops Bundle" (requests slug "ops-bundle", backend returns "ops-bundle-srv")
    fireEvent.change(screen.getByLabelText("Virtual MCP bundle name"), {
      target: { value: "Ops Bundle" },
    });
    fireEvent.click(await saveButton());

    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledWith(
        "/agentcc/connectors/virtual-bundles/",
        {
          slug: "ops-bundle",
          title: "Ops Bundle",
          connectors: ["aws-s3", "aws-lambda"],
          mode: "search",
          require_approval_for_write: true,
        },
      );
    });

    expect(await screen.findByTestId("virtual-mcp-saved-banner")).toHaveTextContent(
      "/mcp/v/ops-bundle-srv",
    );
    expect(screen.getByTestId("virtual-mcp-config")).toHaveTextContent(
      "https://gw.example.com/mcp/v/ops-bundle-srv",
    );
    const copyBtn = screen.getByTestId("copy-virtual-mcp-config");
    expect(copyBtn).toBeEnabled();

    // Clicking Copy writes the exact backend-returned /mcp/v/ops-bundle-srv config to clipboard
    fireEvent.click(copyBtn);
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toContain(
      "https://gw.example.com/mcp/v/ops-bundle-srv",
    );

    // Toggling write-approval switch marks the bundle unsaved again until re-saved
    fireEvent.click(
      screen.getByLabelText("Require human approval for write and destructive tools"),
    );
    expect(screen.getByTestId("copy-virtual-mcp-config")).toBeDisabled();
    expect(screen.getByTestId("virtual-mcp-unsaved-banner")).toBeInTheDocument();
  });

  it("refuses Copy and avoids enforced claim on unsynced save, and shows preview-only state when virtual servers are disabled", async () => {
    axios.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          slug: "enterprise-agent-bundle",
          endpoint_path: "/mcp/v/enterprise-agent-bundle",
          members: ["aws-s3"],
          mode: "search",
          require_approval_for_write: true,
          version: 5,
          gateway_synced: false,
          gateway_warning: "Gateway offline",
        },
      },
    });
    const apps = [
      {
        id: "aws-s3",
        name: "AWS S3",
        servers: [{ server_id: "aws-s3", catalog_ref: "aws-s3/futureagi-rest@1.0.0", connected: true }],
        providers: [{ id: "futureagi-rest", tier: "listed", tools: [{ name: "list_buckets" }] }],
      },
    ];
    const { unmount } = renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        baseUrl="https://gw.example.com/v1"
        apps={apps}
      />,
    );
    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    fireEvent.click(await saveButton());
    const banner = await screen.findByTestId("virtual-mcp-saved-banner");
    expect(banner).not.toHaveTextContent(/\benforced\b/i);
    expect(banner).toHaveTextContent(/pending gateway sync/i);
    expect(screen.getByTestId("copy-virtual-mcp-config")).toBeDisabled();
    unmount();

    // When virtual servers are disabled, drawer must show preview/not-enforced,
    // hide the approval switch, and disable Save + Copy.
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        baseUrl="https://gw.example.com/v1"
        apps={apps}
        virtualServersEnabled={false}
      />,
    );
    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    expect(screen.getByTestId("virtual-mcp-preview-banner")).toHaveTextContent(
      /Preview only.*not mounted or enforced/i,
    );
    expect(
      screen.queryByLabelText("Require human approval for write and destructive tools"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("save-virtual-mcp-bundle")).toBeDisabled();
    expect(screen.getByTestId("copy-virtual-mcp-config")).toBeDisabled();
  });

  it("uses live served catalog counts when apps are provided and only mentions verified when verified > 0", () => {
    const liveApps = [
      {
        id: "github",
        name: "GitHub",
        default_provider: "remote",
        providers: [{ id: "remote", tier: "listed", tools: [{ name: "a" }] }],
      },
      {
        id: "stripe",
        name: "Stripe",
        default_provider: "remote",
        providers: [{ id: "remote", tier: "verified", tools: [{ name: "b" }] }],
      },
      {
        id: "dead-app",
        name: "Dead App",
        status: "coming_soon",
        providers: [],
      },
    ];
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com/v1"
        apps={liveApps}
      />,
    );
    const drawer = screen.getByTestId("tool-router-drawer");
    expect(drawer).toHaveTextContent(
      /2 connectable connectors \(1 verified, 3 catalog-listed/i,
    );
  });

  it("shows live discovered tool counts for remote MCP connectors in Direct mode and falls back to discovered-at-runtime instead of 0 schemas", async () => {
    const remoteApps = [
      {
        id: "aws-knowledge-mcp",
        name: "AWS Knowledge MCP Server",
        servers: [
          {
            server_id: "aws-knowledge-mcp",
            catalog_ref: "aws-knowledge-mcp/vendor@1.0.0",
            connected: true,
          },
        ],
        providers: [{ id: "vendor", tier: "listed", tools: [] }],
      },
      {
        id: "context7",
        name: "Context7",
        servers: [
          {
            server_id: "context7",
            catalog_ref: "context7/vendor@1.0.0",
            connected: true,
          },
        ],
        providers: [{ id: "vendor", tier: "listed", tools: [] }],
      },
    ];

    // Case 1: remote MCP tools not loaded yet -> never displays "Direct tools (0 schemas)"
    axios.get.mockResolvedValueOnce({ data: { result: [] } });
    const { unmount } = renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        gatewayId="gw-remote-empty"
        baseUrl="https://gw.example.com/v1"
        apps={remoteApps}
      />,
    );
    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    expect(
      screen.getByRole("button", { name: /Direct tools \(discovered at runtime\)/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Direct tools \(0 schemas\)/i)).toBeNull();
    unmount();

    // Case 2: live MCP inventory returns 5 AWS + 2 Context7 = 7 tools -> displays "Direct tools (7 schemas)"
    const liveTools = [
      ...Array.from({ length: 5 }, (_, i) => ({
        server_id: "aws-knowledge-mcp",
        name: `aws_tool_${i + 1}`,
      })),
      ...Array.from({ length: 2 }, (_, i) => ({
        server_id: "context7",
        name: `ctx_tool_${i + 1}`,
      })),
    ];
    axios.get.mockResolvedValueOnce({ data: { result: liveTools } });
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        gatewayId="gw-remote-live"
        baseUrl="https://gw.example.com/v1"
        apps={remoteApps}
      />,
    );
    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    expect(
      await screen.findByRole("button", { name: /Direct tools \(7 schemas\)/i }),
    ).toBeInTheDocument();
  });
});

describe("ToolRouterDrawer write-approval preview", () => {
  it("previews held read-only tools on unreviewed servers and lets trusted read-only tools pass", async () => {
    axios.get.mockResolvedValue({
      data: {
        result: [
          {
            server_id: "aws-knowledge",
            upstream_name: "aws___list_regions",
            name: "aws-knowledge__aws___list_regions",
            annotations: { readOnlyHint: true, destructiveHint: false },
          },
          {
            server_id: "docs",
            upstream_name: "search_docs",
            name: "docs__search_docs",
            annotations: { readOnlyHint: true, destructiveHint: false },
          },
          {
            server_id: "docs",
            upstream_name: "update_page",
            name: "docs__update_page",
            annotations: { readOnlyHint: false, destructiveHint: false },
          },
        ],
      },
    });

    const apps = [
      {
        id: "aws-knowledge",
        name: "AWS Knowledge",
        servers: [{ server_id: "aws-knowledge", trusted_annotations: false }],
      },
      {
        id: "docs",
        name: "Docs",
        servers: [{ server_id: "docs", trusted_annotations: true }],
      },
    ];

    renderMcp(
      <ToolRouterDrawer
        open
        onClose={() => {}}
        gatewayId="default"
        apps={apps}
      />,
    );

    fireEvent.click(screen.getByRole("tab", { name: /Virtual MCP/i }));

    await waitFor(() => {
      expect(
        screen.getByTestId("bundle-approval-preview").textContent,
      ).toContain("2 of 3 candidate tools will wait for approval");
    });
    expect(
      screen.getByTestId("bundle-approval-preview-reads").textContent,
    ).toContain("aws-knowledge/aws___list_regions");
    expect(
      screen.getByTestId("bundle-approval-preview-reads").textContent,
    ).not.toContain("docs/search_docs");
  });

  it("does not offer approval, and does not send it, where the gateway has no store for it", async () => {
    store.missing = true;
    try {
      axios.post.mockResolvedValue({
        data: { result: { slug: "docs-bundle", gateway_synced: true } },
      });
      renderMcp(
        <ToolRouterDrawer
          open
          onClose={() => {}}
          gatewayId="default"
          apps={[
            { id: "docs", name: "Docs", servers: [{ server_id: "docs" }] },
          ]}
        />,
      );
      fireEvent.click(screen.getByRole("tab", { name: /Virtual MCP/i }));

      const ask = await screen.findByLabelText(
        "Require human approval for write and destructive tools",
      );
      expect(ask).toBeDisabled();
      expect(ask).not.toBeChecked();
      expect(screen.getByTestId("approval-store-missing")).toHaveTextContent(
        /Approvals can't be turned on until/,
      );
      expect(screen.queryByTestId("bundle-approval-preview")).toBeNull();

      fireEvent.click(await saveButton());
      await waitFor(() => expect(axios.post).toHaveBeenCalled());
      expect(axios.post.mock.calls[0][1]).toMatchObject({
        require_approval_for_write: false,
      });
    } finally {
      store.missing = false;
    }
  });
});

describe.each([
  ["no store", true],
  ["a store", false],
])("the approval rule of a saved bundle, on a gateway with %s", (_l, missing) => {
  const SLUG = "enterprise-agent-bundle";
  const REFUSED = /Every call that needs approval is refused now/;
  let bundles;

  // The endpoint as the server answers it: what is saved is read back.
  const open = (approval, answer = approval, more = {}) => {
    store.missing = missing;
    bundles = approval ? [{ slug: SLUG, approval, ...more }] : [];
    axios.get.mockImplementation(async (url) => ({
      data: { result: url.includes("virtual-bundles") ? { bundles } : [] },
    }));
    axios.post.mockImplementation(async (_url, body) => {
      bundles = [
        {
          slug: body.slug,
          members: body.connectors,
          mode: body.mode,
          approval: answer,
        },
      ];
      return {
        data: {
          result: {
            slug: body.slug,
            members: body.connectors,
            approval: answer,
            require_approval_for_write: ["write", "destructive"].includes(
              answer.require,
            ),
            gateway_synced: true,
          },
        },
      };
    });
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={() => {}}
        gatewayId="default"
        apps={[{ id: "docs", name: "Docs", servers: [{ server_id: "docs" }] }]}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: /Virtual MCP/i }));
  };
  const ask = () =>
    screen.getByLabelText(
      "Require human approval for write and destructive tools",
    );
  const sent = () => axios.post.mock.calls.at(-1)[1];

  afterEach(() => {
    store.missing = false;
  });

  it("keeps the rule for writes on a save", async () => {
    open({ require: "write", validity: "once" });
    const save = await saveButton();
    expect(ask()).toBeChecked();
    expect(ask()).toBeEnabled();
    expect(screen.queryAllByText(REFUSED)).toHaveLength(missing ? 1 : 0);
    fireEvent.click(screen.getByRole("button", { name: /Direct tools/ }));
    fireEvent.click(save);
    expect(
      await screen.findByTestId("virtual-mcp-saved-banner"),
    ).toHaveTextContent("write approval: enforced");
    // Nobody touched the switch, so nothing is said about it.
    expect(sent()).toMatchObject({ mode: "direct" });
    expect(sent()).not.toHaveProperty("require_approval_for_write");
    expect(sent()).not.toHaveProperty("approval_policy");
    expect(ask()).toBeChecked();
  });

  it("does not take a rule for destructive tools for the one for writes", async () => {
    open({
      require: "destructive",
      also_tools: ["docs/read"],
      // Left there by another rule, without effect.
      tools: ["docs/old"],
    });
    const save = await saveButton();
    expect(ask()).not.toBeChecked();
    expect(screen.getByTestId("bundle-stored-rule")).toHaveTextContent(
      "destructive tools, these tools (docs/read), and every tool on an unreviewed server. ",
    );
    fireEvent.click(save);
    const banner = await screen.findByTestId("virtual-mcp-saved-banner");
    expect(sent()).not.toHaveProperty("require_approval_for_write");
    expect(banner).toHaveTextContent("write approval: off");
    expect(banner).toHaveTextContent(
      "It has an approval rule, for destructive tools, these tools (docs/read)",
    );
  });

  it("asks for writes when somebody switches it on", async () => {
    open({ require: "destructive" }, { require: "write" });
    const save = await saveButton();
    if (missing) {
      // Nothing to keep one in.
      expect(ask()).toBeDisabled();
      return;
    }
    fireEvent.click(ask());
    expect(screen.getByTestId("bundle-stored-rule")).toHaveTextContent(
      "Save keeps it, and asks for writes too.",
    );
    fireEvent.click(save);
    expect(
      await screen.findByTestId("virtual-mcp-saved-banner"),
    ).toHaveTextContent("write approval: enforced");
    expect(sent()).toMatchObject({ require_approval_for_write: true });
  });

  it("says what switching it off means, and then sends it outright", async () => {
    open({ require: "write" }, { require: "none" });
    const save = await saveButton();
    expect(screen.queryByTestId("bundle-rule-goes")).toBeNull();
    fireEvent.click(ask());
    expect(screen.getByTestId("bundle-rule-goes")).toHaveTextContent(
      "Its tools then run without approval, except those that the own server of a connector lists.",
    );
    // Another bundle does not inherit the choice, and coming back finds it.
    const name = screen.getByLabelText("Virtual MCP bundle name");
    fireEvent.change(name, { target: { value: "Another" } });
    expect(screen.queryByTestId("bundle-rule-goes")).toBeNull();
    expect(ask().checked).toBe(!missing);
    fireEvent.change(name, { target: { value: SLUG } });
    expect(ask()).not.toBeChecked();

    fireEvent.click(save);
    expect(
      await screen.findByTestId("virtual-mcp-saved-banner"),
    ).toHaveTextContent("write approval: off");
    expect(sent()).toMatchObject({
      require_approval_for_write: false,
      approval_policy: { mode: "none" },
    });
    expect(screen.queryByTestId("bundle-rule-goes")).toBeNull();
    expect(ask()).not.toBeChecked();
  });

  it("starts from the connectors and the mode the bundle has", async () => {
    open({ require: "write" }, undefined, {
      members: ["slack@work"],
      mode: "direct",
    });
    const save = await saveButton();
    const direct = () => screen.getByRole("button", { name: /Direct tools/ });
    expect(direct()).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText(/Bundle connectors \(1 selected\)/)).toBeVisible();
    fireEvent.click(save);
    await screen.findByTestId("virtual-mcp-saved-banner");
    // Its address in the name field is no new title.
    expect(sent()).toEqual({
      slug: SLUG,
      connectors: ["slack@work"],
      mode: "direct",
    });

    fireEvent.click(screen.getByText("Docs (docs)"));
    expect(screen.queryByTestId("virtual-mcp-saved-banner")).toBeNull();
    fireEvent.click(save);
    await screen.findByTestId("virtual-mcp-saved-banner");
    expect(sent().connectors).toEqual(["slack@work", "docs"]);

    // A new bundle starts from the connected apps.
    fireEvent.change(screen.getByLabelText("Virtual MCP bundle name"), {
      target: { value: "Another one" },
    });
    fireEvent.click(await saveButton());
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(3));
    expect(sent()).toMatchObject({
      title: "Another one",
      connectors: ["docs"],
      mode: "search",
    });
  });

  it("does not switch on what is off", async () => {
    open({ require: "none" });
    fireEvent.click(await saveButton());
    await screen.findByTestId("virtual-mcp-saved-banner");
    expect(sent()).not.toHaveProperty("require_approval_for_write");
    expect(sent()).not.toHaveProperty("approval_policy");
  });

  it("names a rule for selected tools and keeps it", async () => {
    open({ require: "listed", tools: ["docs/update_page"] });
    const save = await saveButton();
    expect(ask()).not.toBeChecked();
    const note = screen.getByTestId("bundle-stored-rule");
    expect(note).toHaveTextContent("selected tools (docs/update_page)");
    expect(note).toHaveTextContent("Save keeps it.");
    expect(REFUSED.test(note.textContent)).toBe(missing);
    fireEvent.click(save);
    await screen.findByTestId("virtual-mcp-saved-banner");
    expect(sent()).not.toHaveProperty("approval_policy");
  });

  it("names a rule that a connector brought along", async () => {
    open(null, { require: "write", validity: "once" });
    const save = await saveButton();
    if (!missing) fireEvent.click(ask());
    expect(ask()).not.toBeChecked();
    fireEvent.click(save);
    const banner = await screen.findByTestId("virtual-mcp-saved-banner");
    expect(sent()).toMatchObject({ require_approval_for_write: false });
    expect(banner).toHaveTextContent(
      "Its connectors brought an approval rule along, for write and destructive tools",
    );
    expect(REFUSED.test(banner.textContent)).toBe(missing);
    // It is the bundle's rule now, and can be switched off.
    expect(ask()).toBeChecked();
    expect(ask()).toBeEnabled();
  });
});

it("counts what the own server of a connector holds, and says what a save closed", async () => {
  const tool = (name) => ({
    name,
    upstream_name: name,
    server_id: "docs",
    annotations: { readOnlyHint: true },
  });
  let stored = { slug: "enterprise-agent-bundle", members: ["docs"] };
  axios.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("virtual-bundles")
        ? { bundles: [stored] }
        : { tools: ["read", "find", "list", "peek"].map(tool) },
    },
  }));
  axios.post.mockImplementation(async () => {
    stored = {
      ...stored,
      approval: { require: "write", also_tools: ["docs/read"] },
    };
    return {
      data: {
        result: {
          ...stored,
          closed_tools: ["docs/drop", "slack/*"],
          waiting_tools: [1, 2, 3, 4, 5, 6, 7].map((n) => `docs/read${n}`),
        },
      },
    };
  });
  renderMcp(
    <ToolRouterDrawer
      open
      onClose={() => {}}
      gatewayId="default"
      apps={[
        {
          id: "docs",
          name: "Docs",
          servers: [{ server_id: "docs", trusted_annotations: true }],
        },
      ]}
      ownServers={{
        docs: {
          approval: {
            require: "listed",
            tools: ["docs/read", "find", "List_all_"],
          },
          overrides: { "docs/list": { name: "List allé" } },
        },
      }}
    />,
  );
  fireEvent.click(screen.getByRole("tab", { name: /Virtual MCP/i }));
  const save = await saveButton();
  fireEvent.click(
    screen.getByLabelText(
      "Require human approval for write and destructive tools",
    ),
  );
  await waitFor(() =>
    expect(screen.getByTestId("bundle-approval-preview")).toHaveTextContent(
      "3 of 4 candidate tools will wait for approval",
    ),
  );
  fireEvent.click(save);
  expect(
    await screen.findByTestId("virtual-mcp-saved-banner"),
  ).toHaveTextContent(
    /This save closed, for everybody or for some callers: docs\/drop, slack\/\* \(some or all\)\. .* lists them: docs\/read1, .*docs\/read5 and 2 more\./,
  );
});

it("holds Save until the saved bundles could be read", async () => {
  let down = true;
  axios.get.mockImplementation(async (url) => {
    if (url.includes("virtual-bundles") && down) throw new Error("down");
    return { data: { result: [] } };
  });
  renderMcp(
    <ToolRouterDrawer
      open
      onClose={() => {}}
      gatewayId="default"
      apps={[{ id: "docs", name: "Docs", servers: [{ server_id: "docs" }] }]}
    />,
  );
  fireEvent.click(screen.getByRole("tab", { name: /Virtual MCP/i }));
  const error = await screen.findByTestId("saved-bundles-error", undefined, {
    timeout: 4000,
  });
  expect(error).toHaveTextContent("The saved bundles could not be loaded.");
  expect(screen.getByTestId("save-virtual-mcp-bundle")).toBeDisabled();
  down = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await saveButton();
  expect(screen.queryByTestId("saved-bundles-error")).toBeNull();
});
