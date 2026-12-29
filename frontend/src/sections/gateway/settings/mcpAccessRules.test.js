import { describe, expect, it } from "vitest";
import {
  accessDefaultOf,
  emptyRuleForm,
  formFromRule,
  parseRuleRef,
  ruleFromForm,
  rulesOf,
  splitLines,
  validateRuleForm,
  virtualServerEntries,
  withRules,
} from "./mcpAccessRules";

const form = (over = {}) => ({ ...emptyRuleForm(), ...over });

describe("parseRuleRef", () => {
  it("reads the index of an access.rules[i] name", () => {
    expect(parseRuleRef("access.rules[0]")).toBe(0);
    expect(parseRuleRef("access.rules[12]")).toBe(12);
  });
  it("is null for anything else", () => {
    expect(parseRuleRef("access.default")).toBeNull();
    expect(parseRuleRef("access.rules[x]")).toBeNull();
    expect(parseRuleRef("")).toBeNull();
    expect(parseRuleRef(null)).toBeNull();
  });
});

describe("accessDefaultOf", () => {
  it("is deny when absent and allow only when stored as allow", () => {
    expect(accessDefaultOf(undefined)).toBe("deny");
    expect(accessDefaultOf({})).toBe("deny");
    expect(accessDefaultOf({ access: { default: "allow" } })).toBe("allow");
    expect(accessDefaultOf({ access: { default: "deny" } })).toBe("deny");
  });
});

describe("virtualServerEntries and rulesOf", () => {
  const mcp = {
    virtual_servers: {
      docs: {
        id: "vs_1",
        title: "Docs",
        access: { rules: [{ deny: ["a/b"] }] },
      },
      crm: {},
    },
  };
  it("lists slug, id, title and rules per virtual server", () => {
    expect(virtualServerEntries(mcp)).toEqual([
      {
        slug: "docs",
        id: "vs_1",
        title: "Docs",
        rules: [{ deny: ["a/b"] }],
      },
      { slug: "crm", id: "", title: "", rules: [] },
    ]);
  });
  it("has no entries without virtual servers", () => {
    expect(virtualServerEntries({})).toEqual([]);
    expect(virtualServerEntries(undefined)).toEqual([]);
    expect(rulesOf({ access: { rules: "x" } })).toEqual([]);
  });
});

describe("splitLines", () => {
  it("trims and drops blank lines", () => {
    expect(splitLines(" a/b \n\n  \nc/*\n")).toEqual(["a/b", "c/*"]);
    expect(splitLines("")).toEqual([]);
  });
});

describe("ruleFromForm and formFromRule", () => {
  it("builds an everyone rule with an empty match", () => {
    expect(ruleFromForm(form({ deny: "a/b\n\nc/d" }))).toEqual({
      match: {},
      deny: ["a/b", "c/d"],
    });
  });
  it("builds a rule for specific callers", () => {
    expect(
      ruleFromForm(
        form({
          everyone: false,
          keyIds: "k1\nk2",
          userIds: "u1",
          allow: "x/y",
        }),
      ),
    ).toEqual({
      match: { key_ids: ["k1", "k2"], user_ids: ["u1"] },
      allow: ["x/y"],
    });
  });
  it("keeps keys it does not edit when editing a rule", () => {
    const stored = { match: null, deny: ["a/b"], note: "keep" };
    expect(ruleFromForm(form({ deny: "a/c" }), stored)).toEqual({
      match: {},
      deny: ["a/c"],
      note: "keep",
    });
  });
  it("round-trips a stored rule through the form", () => {
    const stored = {
      match: { agent_ids: ["a1"] },
      allow: ["s/t"],
      deny: ["s/u"],
    };
    const f = formFromRule(stored);
    expect(f).toMatchObject({
      everyone: false,
      agentIds: "a1",
      allow: "s/t",
      deny: "s/u",
    });
    expect(ruleFromForm(f, stored)).toEqual(stored);
  });
  it("reads a null match as everyone", () => {
    expect(formFromRule({ match: null, deny: ["a/b"] }).everyone).toBe(true);
  });
});

describe("validateRuleForm", () => {
  it("needs at least one denied or allowed tool", () => {
    expect(validateRuleForm(form()).tools).toMatch(
      /at least one denied or allowed tool/i,
    );
    expect(validateRuleForm(form({ deny: " \n " })).tools).toBeTruthy();
    expect(validateRuleForm(form({ deny: "a/b" }))).toEqual({});
  });
  it("refuses a duplicate in a list", () => {
    expect(validateRuleForm(form({ deny: "a/b\na/b" })).deny).toMatch(
      /listed twice/i,
    );
    expect(validateRuleForm(form({ allow: "a/b\nc\nc" })).allow).toMatch(
      /listed twice/i,
    );
  });
  it("refuses an entry with spaces", () => {
    expect(validateRuleForm(form({ deny: "a b" })).deny).toMatch(/spaces/i);
  });
  it("needs an id when the rule is for specific callers", () => {
    expect(
      validateRuleForm(form({ everyone: false, deny: "a/b" })).match,
    ).toMatch(/at least one key, agent or user id/i);
    expect(
      validateRuleForm(form({ everyone: false, deny: "a/b", keyIds: "k\nk" }))
        .keyIds,
    ).toMatch(/listed twice/i);
  });
});

describe("withRules", () => {
  it("replaces one virtual server's rules and keeps the rest", () => {
    const mcp = {
      access: { default: "allow" },
      virtual_servers: {
        docs: { id: "vs_1", title: "Docs", access: { keys: ["k"], rules: [] } },
      },
    };
    const next = withRules(mcp, "docs", [{ match: {}, deny: ["a/b"] }]);
    expect(next.access).toEqual({ default: "allow" });
    expect(next.virtual_servers.docs).toEqual({
      id: "vs_1",
      title: "Docs",
      access: { keys: ["k"], rules: [{ match: {}, deny: ["a/b"] }] },
    });
    expect(mcp.virtual_servers.docs.access.rules).toEqual([]);
  });
  // The API refuses a rule without a match object (400 "match: Field
  // required" / "valid dictionary"), so a stored rule with a null or missing
  // match is sent as {} (everyone), which is how the gateway reads it.
  it("sends a stored rule with a null or missing match as applying to everyone", () => {
    const mcp = { virtual_servers: { docs: { access: { rules: [] } } } };
    const next = withRules(mcp, "docs", [
      { match: null, deny: ["a/b"] },
      { deny: ["c/d"] },
      { match: { key_ids: ["k1"] }, allow: ["e/f"] },
    ]);
    expect(next.virtual_servers.docs.access.rules).toEqual([
      { match: {}, deny: ["a/b"] },
      { match: {}, deny: ["c/d"] },
      { match: { key_ids: ["k1"] }, allow: ["e/f"] },
    ]);
  });
});
