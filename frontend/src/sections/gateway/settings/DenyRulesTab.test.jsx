import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, waitFor, within } from "src/utils/test-utils";

import DenyRulesTab from "./DenyRulesTab";

const state = vi.hoisted(() => ({
  role: "Owner",
  org: { data: null, isLoading: false, error: null, refetch: () => {} },
  mutate: null,
}));

const LEVELS = { Owner: 15, Admin: 8, Member: 3, Viewer: 1 };
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: LEVELS[state.role] }),
}));

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => state.org,
}));

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw1" }),
}));

vi.mock("../hooks/useConfigPatch", async (original) => ({
  ...(await original()),
  useConfigPatch: () => ({ mutate: state.mutate, isPending: false }),
}));

vi.mock("./DenyListPanels", () => ({
  default: (props) => (
    <div
      data-testid="deny-list-panels"
      data-focus-list={props.focusList || ""}
      data-focus-item={props.focusItem || ""}
    />
  ),
}));

const RULE_1 = { match: null, deny: ["crm/delete_*"] };
const RULE_2 = { match: { key_ids: ["key_a"] }, allow: ["crm/read"] };

const CONFIG = {
  version: 3,
  cache: { enabled: true },
  mcp: {
    access: { default: "deny" },
    servers: { crm: { url: "https://crm.example.com" } },
    virtual_servers: {
      docs: {
        id: "vs_DOCS",
        title: "Docs server",
        members: ["crm"],
        access: { keys: ["k"], rules: [RULE_1, RULE_2] },
      },
      empty: { id: "vs_EMPTY", title: "Empty server" },
    },
  },
};

const setUrl = (query = "tab=deny-rules") =>
  window.history.pushState({}, "", `/?${query}`);

const docs = () => screen.getByTestId("virtual-server-docs");

describe("Deny rules tab", () => {
  beforeEach(() => {
    state.role = "Owner";
    state.org = {
      data: CONFIG,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    };
    state.mutate = vi.fn();
    setUrl();
  });

  it("lists each virtual server's rules in order", () => {
    render(<DenyRulesTab />);
    const section = within(docs());
    expect(section.getByText("Docs server")).toBeInTheDocument();
    expect(section.getByText("docs")).toBeInTheDocument();
    const first = within(screen.getByTestId("access-rule-docs-0"));
    expect(first.getByText("#1")).toBeInTheDocument();
    expect(first.getByText("Everyone")).toBeInTheDocument();
    expect(first.getByText("crm/delete_*")).toBeInTheDocument();
    const second = within(screen.getByTestId("access-rule-docs-1"));
    expect(second.getByText("#2")).toBeInTheDocument();
    expect(second.getByText(/key_a/)).toBeInTheDocument();
    expect(second.getByText("crm/read")).toBeInTheDocument();
  });

  it("says a virtual server has no access rules", () => {
    render(<DenyRulesTab />);
    expect(
      within(screen.getByTestId("virtual-server-empty")).getByText(
        "No access rules",
      ),
    ).toBeInTheDocument();
  });

  it("says there are no virtual servers and where they are made", () => {
    state.org.data = { mcp: {} };
    render(<DenyRulesTab />);
    expect(screen.getByText("No virtual servers yet")).toBeInTheDocument();
    expect(
      screen.getByText(/Gateway > MCP > Virtual servers/),
    ).toBeInTheDocument();
  });

  it("shows the default as Deny when it is not stored", () => {
    state.org.data = { mcp: {} };
    render(<DenyRulesTab />);
    expect(
      within(screen.getByTestId("mcp-access-default")).getByText("Deny"),
    ).toBeInTheDocument();
  });

  it("shows a read failure as an error", () => {
    state.org = {
      data: undefined,
      isLoading: false,
      error: new Error("boom"),
      refetch: vi.fn(),
    };
    render(<DenyRulesTab />);
    expect(screen.getByRole("alert")).toHaveTextContent(/couldn't load/i);
  });

  it("shows a skeleton while loading", () => {
    state.org = { data: undefined, isLoading: true, error: null };
    render(<DenyRulesTab />);
    expect(screen.getByTestId("deny-rules-loading")).toBeInTheDocument();
  });

  it("saves a changed access default and nothing else", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(screen.getByRole("combobox", { name: /default access/i }));
    await user.click(screen.getByRole("option", { name: "Allow" }));
    expect(state.mutate).toHaveBeenCalledTimes(1);
    expect(state.mutate.mock.calls[0][0]).toEqual({
      gatewayId: "gw1",
      patch: { mcp: { access: { default: "allow" } } },
      saved: CONFIG,
    });
  });

  it("adds a rule and sends the whole rules array without touching other fields", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(within(docs()).getByRole("button", { name: "Add rule" }));
    const dialog = screen.getByRole("dialog");
    await user.type(
      within(dialog).getByRole("textbox", { name: "Denied tools" }),
      "crm/drop_*{Enter}crm/wipe",
    );
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    expect(state.mutate).toHaveBeenCalledTimes(1);
    const sent = state.mutate.mock.calls[0][0];
    expect(sent.gatewayId).toBe("gw1");
    expect(sent.saved).toBe(CONFIG);
    expect(sent.patch).toEqual({
      mcp: {
        virtual_servers: {
          docs: {
            access: {
              rules: [
                // The API requires a match object; a stored null is sent as {}.
                { ...RULE_1, match: {} },
                RULE_2,
                { match: {}, deny: ["crm/drop_*", "crm/wipe"] },
              ],
            },
          },
        },
      },
    });
  });

  it("adds a rule for specific callers", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(
      within(screen.getByTestId("virtual-server-empty")).getByRole("button", {
        name: "Add rule",
      }),
    );
    const dialog = screen.getByRole("dialog");
    await user.click(
      within(dialog).getByRole("radio", { name: "Specific callers" }),
    );
    await user.type(
      within(dialog).getByRole("textbox", { name: "Key ids" }),
      "key_z",
    );
    await user.type(
      within(dialog).getByRole("textbox", { name: "Allowed tools" }),
      "crm/read",
    );
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    expect(state.mutate.mock.calls[0][0].patch).toEqual({
      mcp: {
        virtual_servers: {
          empty: {
            access: {
              rules: [{ match: { key_ids: ["key_z"] }, allow: ["crm/read"] }],
            },
          },
        },
      },
    });
  });

  it("edits one rule and keeps the others in place", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(
      within(screen.getByTestId("access-rule-docs-1")).getByRole("button", {
        name: "Edit",
      }),
    );
    const dialog = screen.getByRole("dialog");
    const allowed = within(dialog).getByRole("textbox", {
      name: "Allowed tools",
    });
    expect(allowed).toHaveValue("crm/read");
    await user.type(allowed, "{Enter}crm/list");
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    expect(state.mutate.mock.calls[0][0].patch).toEqual({
      mcp: {
        virtual_servers: {
          docs: {
            access: {
              rules: [
                // The API requires a match object; a stored null is sent as {}.
                { ...RULE_1, match: {} },
                {
                  match: { key_ids: ["key_a"] },
                  allow: ["crm/read", "crm/list"],
                },
              ],
            },
          },
        },
      },
    });
  });

  it("asks before removing a rule, then sends the remaining rules", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(
      within(screen.getByTestId("access-rule-docs-0")).getByRole("button", {
        name: "Remove",
      }),
    );
    expect(state.mutate).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent("Remove rule #1?");
    await user.click(
      within(dialog).getByRole("button", { name: "Remove rule" }),
    );
    expect(state.mutate.mock.calls[0][0].patch).toEqual({
      mcp: {
        virtual_servers: { docs: { access: { rules: [RULE_2] } } },
      },
    });
  });

  describe("when someone else changes the rules during an edit", () => {
    const RULE_3 = { match: { user_ids: ["user_b"] }, deny: ["crm/write"] };
    const listed = (version, rules) => ({
      ...CONFIG,
      version,
      mcp: {
        ...CONFIG.mcp,
        virtual_servers: {
          docs: {
            ...CONFIG.mcp.virtual_servers.docs,
            access: { keys: ["k"], rules },
          },
        },
      },
    });
    const OPENED = listed(3, [RULE_2, RULE_3]);
    const NEWER = listed(4, [RULE_3]);
    const open = (index, name) =>
      userEvent.click(
        within(screen.getByTestId(`access-rule-docs-${index}`)).getByRole(
          "button",
          { name },
        ),
      );
    const inDialog = (name) =>
      userEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", { name }),
      );
    const sentRules = (patch) =>
      patch.mcp.virtual_servers.docs.access.rules.map(
        ({ allow, deny }) => allow || deny,
      );

    beforeEach(() => {
      state.org.data = OPENED;
    });

    it.each([
      [
        "an edit",
        async (rerender) => {
          await open(0, "Edit");
          state.org = { ...state.org, data: NEWER };
          rerender(<DenyRulesTab />);
          await userEvent.type(
            screen.getByRole("textbox", { name: "Allowed tools" }),
            "{Enter}crm/list",
          );
          await inDialog("Save rule");
        },
        [["crm/read", "crm/list"], ["crm/write"]],
      ],
      [
        "a removal",
        async (rerender) => {
          await open(0, "Remove");
          state.org = { ...state.org, data: NEWER };
          rerender(<DenyRulesTab />);
          await inDialog("Remove rule");
        },
        [["crm/write"]],
      ],
    ])(
      "saves %s against the rules it was opened on, and closes it when refused",
      async (_, change, rules) => {
        const { rerender } = render(<DenyRulesTab />);
        await change(rerender);

        const [{ patch, saved }, callbacks] = state.mutate.mock.lastCall;
        expect(saved).toBe(OPENED);
        expect(sentRules(patch)).toEqual(rules);

        act(() => callbacks.onError({ statusCode: 400 }));
        expect(screen.getByRole("dialog")).toBeInTheDocument();
        act(() => callbacks.onError({ statusCode: 409 }));
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
        expect(
          within(screen.getByTestId("access-rule-docs-0")).getByText(
            "crm/write",
          ),
        ).toBeInTheDocument();

        // A second try starts from the rules shown now.
        await open(0, "Edit");
        await inDialog("Save rule");
        expect(state.mutate.mock.lastCall[0].saved).toBe(NEWER);
      },
    );
  });

  it("keeps the rule when the removal is cancelled", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(
      within(screen.getByTestId("access-rule-docs-0")).getByRole("button", {
        name: "Remove",
      }),
    );
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );
    expect(state.mutate).not.toHaveBeenCalled();
  });

  it("blocks saving a rule with no tools and says why", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(within(docs()).getByRole("button", { name: "Add rule" }));
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    expect(
      within(dialog).getByText(/at least one denied or allowed tool/i),
    ).toBeInTheDocument();
    expect(state.mutate).not.toHaveBeenCalled();
  });

  it("blocks saving a rule with a duplicate tool", async () => {
    const user = userEvent.setup();
    render(<DenyRulesTab />);
    await user.click(within(docs()).getByRole("button", { name: "Add rule" }));
    const dialog = screen.getByRole("dialog");
    await user.type(
      within(dialog).getByRole("textbox", { name: "Denied tools" }),
      "a/b{Enter}a/b",
    );
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    expect(within(dialog).getByText(/listed twice/i)).toBeInTheDocument();
    expect(state.mutate).not.toHaveBeenCalled();
  });

  it.each(["Member", "Viewer"])(
    "shows %s the rules read-only with who can change them",
    (role) => {
      state.role = role;
      render(<DenyRulesTab />);
      expect(screen.getByText("crm/delete_*")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Add rule" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
      expect(screen.queryByRole("combobox")).toBeNull();
      expect(
        screen.getAllByText(/Only an Owner or Admin can change/).length,
      ).toBeGreaterThan(0);
    },
  );

  it("highlights the rule a deep link names by virtual server slug", () => {
    setUrl(
      `tab=deny-rules&rule=${encodeURIComponent("access.rules[1]")}&vs=docs`,
    );
    render(<DenyRulesTab />);
    expect(screen.getByTestId("access-rule-docs-1")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(screen.getByTestId("access-rule-docs-0")).not.toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(screen.getByText("Named in the refusal")).toBeInTheDocument();
  });

  it("highlights the rule a deep link names by virtual server id", () => {
    setUrl(
      `tab=deny-rules&rule=${encodeURIComponent("access.rules[1]")}&vs=${encodeURIComponent("vs_DOCS")}`,
    );
    render(<DenyRulesTab />);
    expect(screen.getByTestId("access-rule-docs-1")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
  });

  it("highlights nothing for a rule link without a virtual server", () => {
    setUrl(`tab=deny-rules&rule=${encodeURIComponent("access.rules[1]")}`);
    render(<DenyRulesTab />);
    expect(document.querySelector('[data-highlighted="true"]')).toBeNull();
    expect(screen.getByTestId("access-rule-docs-1")).toBeInTheDocument();
  });

  it("highlights the access default for rule=access.default", () => {
    setUrl("tab=deny-rules&rule=access.default");
    render(<DenyRulesTab />);
    expect(screen.getByTestId("mcp-access-default")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(screen.getByTestId("access-rule-docs-1")).not.toHaveAttribute(
      "data-highlighted",
      "true",
    );
  });

  it("hands a list link to the deny list panels", () => {
    setUrl(
      `tab=deny-rules&list=managed_models.deny_vendors&item=${encodeURIComponent("acme corp")}`,
    );
    render(<DenyRulesTab />);
    const panels = screen.getByTestId("deny-list-panels");
    expect(panels).toHaveAttribute(
      "data-focus-list",
      "managed_models.deny_vendors",
    );
    expect(panels).toHaveAttribute("data-focus-item", "acme corp");
  });

  it("hands the deny list panels no focus without a list link", () => {
    render(<DenyRulesTab />);
    expect(screen.getByTestId("deny-list-panels")).toHaveAttribute(
      "data-focus-list",
      "",
    );
  });
});
