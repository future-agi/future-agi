import { describe, expect, it } from "vitest";
import {
  denyRulesHref,
  refusalSettingsLink,
  runGuardHref,
} from "./settingsLinks";

const BASE = "/dashboard/gateway/settings";

describe("settings deep links", () => {
  it("builds the run guard link", () => {
    expect(runGuardHref()).toBe(`${BASE}?tab=run-guard&limit=max_calls`);
    expect(runGuardHref("on_breach")).toBe(
      `${BASE}?tab=run-guard&limit=on_breach`,
    );
  });

  it("builds deny rules links and leaves out absent params", () => {
    expect(denyRulesHref({})).toBe(`${BASE}?tab=deny-rules`);
    expect(denyRulesHref({ rule: "access.rules[1]", vs: "vs_X" })).toBe(
      `${BASE}?tab=deny-rules&rule=access.rules%5B1%5D&vs=vs_X`,
    );
    expect(denyRulesHref({ rule: "access.default" })).toBe(
      `${BASE}?tab=deny-rules&rule=access.default`,
    );
    expect(
      denyRulesHref({ list: "tool_policy.deny", item: "crm__delete" }),
    ).toBe(`${BASE}?tab=deny-rules&list=tool_policy.deny&item=crm__delete`);
  });
});

describe("refusalSettingsLink", () => {
  const tool = (extra) => ({
    error_code: "tool_denied",
    denied_by: "policy",
    virtual_server_id: "vs_X",
    ...extra,
  });

  it("links a run guard refusal to the max_calls limit", () => {
    const link = { href: `${BASE}?tab=run-guard&limit=max_calls` };
    expect(
      refusalSettingsLink({
        error_category: "denied",
        error_code: "agent_envelope_exceeded",
        metadata: { denied_by: "run_guard" },
      }),
    ).toMatchObject(link);
    expect(
      refusalSettingsLink({ error_code: "agent_run_paused" }),
    ).toMatchObject(link);
    expect(refusalSettingsLink({ denied_by: "run_guard" }).label).toBe(
      "Open the run guard limit",
    );
  });

  // runguard.go also answers a stopped run (agent_run_stopped) and an
  // unreadable run state (policy_unavailable) as the run_guard layer; neither
  // comes from the tool-call limit, so neither opens it.
  it("does not link a stopped run or an unreadable run state to the limit", () => {
    for (const code of ["agent_run_stopped", "policy_unavailable"]) {
      expect(
        refusalSettingsLink({
          error_category: "denied",
          error_code: code,
          metadata: { denied_by: "run_guard" },
        }),
      ).toBeNull();
      expect(
        refusalSettingsLink({ error_code: code, denied_by: "run_guard" }),
      ).toBeNull();
    }
  });

  it("links a virtual server access rule with its server", () => {
    expect(
      refusalSettingsLink(
        tool({
          error_message:
            'Tool "srv__echo" was refused: the virtual server access rule (access.rules[1]) blocks it. An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by using Edit or Remove on rule #2 of this virtual server under MCP access rules, or give the caller access to another virtual server that serves this tool in Gateway > MCP > Virtual servers.',
        }),
      ).href,
    ).toBe(`${BASE}?tab=deny-rules&rule=access.rules%5B1%5D&vs=vs_X`);
  });

  it("links the access default", () => {
    expect(
      refusalSettingsLink(
        tool({
          error_message:
            'Tool "srv__echo" was refused: the organization\'s MCP access default (access.default) is Deny. An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by changing Default access under MCP access default to Allow, which opens every organization server to every key bound to no virtual server. To allow it more narrowly, in Gateway > MCP > Virtual servers turn on Organization default for a virtual server that serves this tool, or add this key under Who can use it on one (that limits the server to the keys named there).',
        }),
      ).href,
    ).toBe(`${BASE}?tab=deny-rules&rule=access.default`);
  });

  it("links to the page alone when the record carries no message", () => {
    expect(
      refusalSettingsLink({
        error_category: "denied",
        error_code: "tool_denied",
        metadata: { denied_by: "policy" },
      }).href,
    ).toBe(`${BASE}?tab=deny-rules`);
  });

  it("gives no link for rules that are not on the page", () => {
    [
      "(key.mcp_allowed_tools)",
      "(key.mcp_denied_tools)",
      "(policy:pol_1)",
      "(header)",
      "(callback)",
    ].forEach((named) => {
      expect(
        refusalSettingsLink(tool({ error_message: `blocked ${named}` })),
      ).toBeNull();
    });
  });

  it("links the managed model refusal to the deny models list", () => {
    expect(
      refusalSettingsLink({
        error_code: "model_not_permitted",
        error_message:
          "your organization's managed_models policy does not allow gpt-4o",
      }).href,
    ).toBe(
      `${BASE}?tab=deny-rules&list=managed_models.deny_models&item=gpt-4o`,
    );
  });

  it("gives no link for a key model refusal", () => {
    expect(
      refusalSettingsLink({
        error_code: "model_not_permitted",
        error_message: "API key does not have access to model: gpt-4o",
      }),
    ).toBeNull();
  });

  it("gives no link for budget, rate limit, registry or guardrail refusals", () => {
    [
      { error_code: "tool_budget_exhausted", denied_by: "budget" },
      { error_code: "tool_rate_limited", denied_by: "rate_limit" },
      { error_code: "unknown_tool", denied_by: "registry" },
      { error_code: "tool_call_blocked", denied_by: "policy" },
      { error_category: "budget" },
      null,
    ].forEach((record) => expect(refusalSettingsLink(record)).toBeNull());
  });
});
