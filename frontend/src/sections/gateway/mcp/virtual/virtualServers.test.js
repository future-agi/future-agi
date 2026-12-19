import { describe, expect, it } from "vitest";

import { DEMO_MCP } from "../testing/renderMcp";
import {
  accessSummary,
  catalogTag,
  connectorServerIds,
  parseMember,
  toolCandidates,
  trustedServerIds,
  formFromEntry,
  globMatch,
  mcpEndpoint,
  notEnforced,
  slugFromTitle,
  slugError,
  virtualServerPatch,
  virtualServerRows,
  virtualServerStatus,
} from "./virtualServers";

const TOOLS = [
  {
    name: "crm-tools__find_account",
    server_id: "crm-tools",
    upstream_name: "find_account",
  },
  {
    name: "crm-tools__log_activity",
    server_id: "crm-tools",
    upstream_name: "log_activity",
  },
  {
    name: "support-tools__create_ticket",
    server_id: "support-tools",
    upstream_name: "create_ticket",
  },
  {
    name: "support-tools__delete_customer_data",
    server_id: "support-tools",
    upstream_name: "delete_customer_data",
  },
];

describe("virtual server helpers", () => {
  it("builds the MCP endpoint from the gateway's OpenAI base URL", () => {
    expect(mcpEndpoint("http://localhost:28490/v1", "support-desk")).toBe(
      "http://localhost:28490/mcp/v/support-desk",
    );
    expect(mcpEndpoint("https://gw.example.com/v1/", "")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(mcpEndpoint("", "x")).toBeNull();
  });

  it("matches the gateway's globs: * spans any run, / included", () => {
    expect(globMatch("support-tools/*", "support-tools/create_ticket")).toBe(
      true,
    );
    expect(globMatch("*/delete_*", "support-tools/delete_customer_data")).toBe(
      true,
    );
    expect(globMatch("crm-tools/find_account", "crm-tools/find_account")).toBe(
      true,
    );
    expect(globMatch("crm-tools/find", "crm-tools/find_account")).toBe(false);
  });

  it("lists filtered upstream candidates without claiming composed names", () => {
    const entry = {
      members: ["support-tools", "crm-tools"],
      naming: "prefixed",
      tools: { exclude: ["*/delete_*"] },
      overrides: { "crm-tools/log_activity": { hidden: true } },
    };
    expect(toolCandidates(entry, TOOLS).map((t) => t.ref)).toEqual([
      "crm-tools/find_account",
      "support-tools/create_ticket",
    ]);
    expect(
      toolCandidates({ members: ["crm-tools"], naming: "flat" }, TOOLS).map(
        (t) => t.ref,
      ),
    ).toEqual(["crm-tools/find_account", "crm-tools/log_activity"]);
    expect(
      toolCandidates(
        {
          members: ["crm-tools", "support-tools"],
          tools: { include: ["support-tools/*"] },
        },
        TOOLS,
      ),
    ).toHaveLength(2);
  });

  it.each([undefined, null])("does not invent a zero count for unknown inventory (%s)", (tools) => {
    expect(virtualServerRows(DEMO_MCP, tools, "")[0].candidateCount).toBeNull();
    expect(virtualServerRows(DEMO_MCP, [], "")[0].candidateCount).toBe(0);
  });

  it("lists every virtual server with its endpoint, members and tools", () => {
    const rows = virtualServerRows(
      DEMO_MCP,
      TOOLS,
      "http://localhost:28490/v1",
    );
    expect(rows).toEqual([
      expect.objectContaining({
        slug: "support-desk",
        id: "vs_01M5CA9CSQ7WV0A7Z7W8T71E58",
        title: "Support desk",
        members: ["support-tools", "crm-tools"],
        candidateCount: 4,
        endpoint: "http://localhost:28490/mcp/v/support-desk",
      }),
    ]);
  });

  it("names what a virtual server stores but the gateway does not enforce", () => {
    expect(notEnforced(DEMO_MCP.virtual_servers["support-desk"])).toEqual([]);
    expect(
      notEnforced({
        mode: "search",
        budgets: { rpm_per_key: 10, max_tool_usd_per_run: 1 },
        step_profiles: { act: { include: ["*"] } },
        approval: { require: "none" },
      }).map((item) => item.key),
    ).toEqual(["budgets"]);
  });

  it("never calls search mode or step profiles unenforced: the gateway applies both", () => {
    // hook_list_toolset.go and hook_metatool.go (M30): a search-mode virtual
    // server lists search_tools, describe_tool and call_tool in place of its
    // tools, and a step profile narrows what a step is offered.
    expect(notEnforced({ mode: "search" })).toEqual([]);
    expect(notEnforced({ step_profiles: { act: { include: ["*"] } } })).toEqual(
      [],
    );
  });

  it("says who may use a virtual server", () => {
    expect(accessSummary(undefined)).toBe("Every key in the organization");
    expect(accessSummary({ default_for_org: true })).toBe(
      "Every key (organization default)",
    );
    expect(accessSummary({ keys: ["k1", "k2"], agents: ["a1"] })).toBe(
      "2 keys, 1 agent",
    );
  });

  it("persists workspace groups in access.users while keeping direct users, keys, and agents compatible", () => {
    expect(
      accessSummary({
        keys: ["k1"],
        users: ["group:ws-eng", "group:ws-ops", "user-42"],
      }),
    ).toBe("1 key, 2 groups, 1 user");

    const stored = {
      title: "Engineering bundle",
      members: ["github"],
      naming: "prefixed",
      access: {
        keys: ["k1"],
        users: ["user-42", "group:ws-eng"],
      },
    };
    const form = formFromEntry(stored, "eng-bundle");
    expect(form.groups).toEqual(["ws-eng"]);

    // Adding a second group keeps direct user-42 untouched.
    const patchAdd = virtualServerPatch(
      { ...form, groups: ["ws-eng", "ws-ops"] },
      stored,
    );
    expect(patchAdd.virtual_servers["eng-bundle"].access).toEqual({
      keys: ["k1"],
      agents: null,
      users: ["user-42", "group:ws-eng", "group:ws-ops"],
      default_for_org: null,
    });

    // Clearing all groups preserves direct user-42.
    const patchClear = virtualServerPatch({ ...form, groups: [] }, stored);
    expect(patchClear.virtual_servers["eng-bundle"].access).toEqual({
      keys: ["k1"],
      agents: null,
      users: ["user-42"],
      default_for_org: null,
    });
  });

  it("derives and checks slugs the way the API does", () => {
    expect(slugFromTitle("Billing desk (EU)")).toBe("billing-desk-eu");
    expect(slugError("billing-desk", [])).toBe("");
    expect(slugError("Billing", [])).toMatch(/lowercase/);
    expect(slugError("support-desk", ["support-desk"])).toMatch(/already/);
    expect(slugError("", [])).toMatch(/required/i);
  });

  it("creates a virtual server without an id and with only enforced fields", () => {
    const form = {
      ...formFromEntry(null),
      title: "Billing desk",
      slug: "billing-desk",
      members: ["crm-tools"],
    };
    expect(virtualServerPatch(form, null)).toEqual({
      virtual_servers: {
        "billing-desk": {
          title: "Billing desk",
          description: null,
          members: ["crm-tools"],
          naming: "prefixed",
          tools: null,
          access: null,
        },
      },
    });
  });

  it("edits a stored one as a merge patch that leaves the rest as stored", () => {
    const stored = DEMO_MCP.virtual_servers["support-desk"];
    const form = {
      ...formFromEntry(stored, "support-desk"),
      title: "Support desk (EU)",
      keys: ["key_1"],
    };
    const patch = virtualServerPatch(form, stored);
    const entry = patch.virtual_servers["support-desk"];
    expect(entry).toEqual({
      title: "Support desk (EU)",
      description: "Tools the support bot may call",
      members: ["support-tools", "crm-tools"],
      naming: "prefixed",
      tools: null,
      access: { keys: ["key_1"], agents: null, default_for_org: null },
    });
    // The id, the mode and the stored approval are not sent: the merge keeps them.
    expect(entry).not.toHaveProperty("id");
    expect(entry).not.toHaveProperty("approval");
    expect(entry).not.toHaveProperty("mode");
  });

  it("reports MCP status without claiming candidates are served", () => {
    expect(virtualServerStatus({ kind: "on" }, 2)).toEqual({
      tone: "healthy",
      label: "MCP on",
    });
    expect(virtualServerStatus({ kind: "on" }, 0)).toEqual({
      tone: "neutral",
      label: "No candidates",
    });
    // No servers at all: nothing to serve.
    expect(virtualServerStatus({ kind: "empty" }, 0)).toEqual({
      tone: "neutral",
      label: "No candidates",
    });
    ["gateway_off", "org_off"].forEach((kind) => {
      expect(virtualServerStatus({ kind }, 2)).toEqual({
        tone: "neutral",
        label: "MCP off",
      });
      expect(virtualServerStatus({ kind }, 0)).toEqual({
        tone: "neutral",
        label: "MCP off",
      });
    });
    // Never green before the gateway has answered, or when it cannot.
    ["loading", "status_error", "unreachable", "not_reported"].forEach(
      (kind) => {
        expect(virtualServerStatus({ kind }, 2)).toEqual({
          tone: "neutral",
          label: "Status unknown",
        });
      },
    );
    expect(virtualServerStatus(undefined, 2)).toEqual({
      tone: "neutral",
      label: "Status unknown",
    });
  });
});

// With MCP on, a row read "No tools" while the tool list was
// still loading, and for good when that read failed.
describe("virtualServerStatus before the tool list is known", () => {
  it("says Status unknown while the tools load or when their read failed", () => {
    for (const toolsKnown of [false]) {
      expect(virtualServerStatus({ kind: "on" }, 0, { toolsKnown })).toEqual({
        tone: "neutral",
        label: "Status unknown",
      });
      expect(virtualServerStatus({ kind: "on" }, 2, { toolsKnown })).toEqual({
        tone: "neutral",
        label: "Status unknown",
      });
    }
  });

  it("still says MCP off when the gateway says so, tools or not", () => {
    expect(
      virtualServerStatus({ kind: "gateway_off" }, 0, { toolsKnown: false }),
    ).toEqual({ tone: "neutral", label: "MCP off" });
  });

  it("reads the tool count once the tools are known", () => {
    expect(
      virtualServerStatus({ kind: "on" }, 0, { toolsKnown: true }),
    ).toEqual({ tone: "neutral", label: "No candidates" });
  });
});

// A server with a catalog record is a connector's. The record is read as
// the gateway reads it: the first spelling present, even when null.
describe("connector servers", () => {
  it("reads a server's catalog record under the first spelling present", () => {
    expect(catalogTag({ catalog_ref: "acme-docs/acme-mcp@1.2.0" })).toBe(
      "acme-docs/acme-mcp@1.2.0",
    );
    expect(catalogTag({ catalogRef: "camel-notes/camel-mcp@1.0.0" })).toBe(
      "camel-notes/camel-mcp@1.0.0",
    );
    expect(
      catalogTag({ catalog_ref: null, catalogRef: "n-app/n-mcp@1.0.0" }),
    ).toBe("");
    expect(catalogTag({ catalog_ref: "" })).toBe("");
    expect(catalogTag({ url: "https://wiki.example.com/mcp" })).toBe("");
    expect(catalogTag(undefined)).toBe("");
  });

  it("lists the connector servers of an mcp section, sorted", () => {
    expect(
      connectorServerIds({
        servers: {
          wiki: { url: "https://wiki.example.com/mcp" },
          "zeta-docs": { catalog_ref: "zeta-docs/zeta-mcp@1.0.0" },
          "acme-docs": { catalogRef: "acme-docs/acme-mcp@1.2.0" },
          "null-first": { catalog_ref: null, catalogRef: "a-app/a-mcp@1.0.0" },
        },
      }),
    ).toEqual(["acme-docs", "zeta-docs"]);
    expect(connectorServerIds({})).toEqual([]);
    expect(connectorServerIds(undefined)).toEqual([]);
  });

  it("cuts a member at its first @ only when both sides are set", () => {
    expect(parseMember("acme-docs@work")).toEqual({
      id: "acme-docs@work",
      server: "acme-docs",
      account: "work",
    });
    for (const id of ["acme-docs", "acme-docs@", "@work"]) {
      expect(parseMember(id)).toEqual({ id, server: id, account: "" });
    }
  });
});

describe("trustedServerIds", () => {
  it("reads trusted_annotations under the first spelling present; unset or null is not trusted", () => {
    expect(
      trustedServerIds({
        servers: {
          plain: {},
          snake: { trusted_annotations: true },
          camel: { trustedAnnotations: true },
          off: { trusted_annotations: false, trustedAnnotations: true },
          nulled: { trusted_annotations: null, trustedAnnotations: true },
          text: { trusted_annotations: "true" },
          broken: null,
        },
      }),
    ).toEqual(["camel", "snake"]);
    expect(trustedServerIds(undefined)).toEqual([]);
  });
});

describe("toolCandidates approval inputs", () => {
  it("carries each tool's hints and the names an approval pattern matches", () => {
    const [candidate] = toolCandidates({ members: ["docs@work"] }, [
      {
        name: "docs__search",
        server_id: "docs",
        upstream_name: "search",
        annotations: { readOnlyHint: true },
      },
    ]);
    expect(candidate.annotations).toEqual({ readOnlyHint: true });
    expect(candidate.approvalNames).toEqual([
      "docs@work/search",
      "docs/search",
      "docs__search",
    ]);
  });
});
