import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, it, expect } from "vitest";
import {
  DEFAULT_TIER_DEFAULTS,
  FLOW_CONTROL_DEFAULTS,
  MAX_BUDGET_BYTES_DEFAULT,
  SCANNING_DEFAULTS,
  buildFirewallPatch,
  buildGuardrailsMergePatch,
  buildGuardrailsPayload,
  extractOrgGuardrailChecks,
  formatBytesLabel,
  hasFirewallV2Changed,
  hasGuardrailsChanged,
  parseFirewallV2Form,
  parseGuardrailsForm,
  validateBudgetBytes,
  validateJsonPointer,
  validateJsonPointers,
  validateOrgCheckName,
  validatePolicyComboDraft,
  validatePolicyRuleDraft,
  validatePolicyWhenExpr,
} from "./firewallSchema";

const ADMIN_SCHEMA_PATH = path.resolve(
  process.cwd(),
  "..",
  "api_contracts/gateway/agentcc-admin.schema.json",
);
const ADMIN_SCHEMA = JSON.parse(fs.readFileSync(ADMIN_SCHEMA_PATH, "utf8"));

function allowedKeys(defName) {
  return Object.keys(ADMIN_SCHEMA.$defs[defName].properties);
}

describe("firewallSchema", () => {
  it("applies exact config_mcp.go defaults when mcp config is empty", () => {
    const parsed = parseFirewallV2Form({});
    expect(parsed.scanning.descriptions).toBe(SCANNING_DEFAULTS.descriptions);
    expect(parsed.scanning.shadow).toBe(SCANNING_DEFAULTS.shadow);
    expect(parsed.scanning.arguments.promptInjection.enabled).toBe(false);
    expect(parsed.scanning.results.promptInjection.enabled).toBe(false);
    expect(parsed.scanning.arguments.pii.enabled).toBe(false);
    expect(parsed.scanning.results.pii.enabled).toBe(false);
    expect(parsed.scanning.arguments.secrets.enabled).toBe(false);
    expect(parsed.scanning.results.secrets.enabled).toBe(false);
    expect(parsed.scanning.arguments.attachedChecks).toEqual([]);
    expect(parsed.scanning.results.attachedChecks).toEqual([]);
    expect(parsed.policy.defaultTier).toEqual(DEFAULT_TIER_DEFAULTS);
    expect(parsed.policy.rules).toEqual([]);
    expect(parsed.policy.combos).toEqual([]);
    expect(parsed.flowControl).toEqual({
      mode: FLOW_CONTROL_DEFAULTS.mode,
      onEgressAfterTaint: FLOW_CONTROL_DEFAULTS.on_egress_after_taint,
    });
    expect(parsed.shaping).toEqual({
      defaultBudgetBytes: "",
      defaultProject: [],
      overrides: [],
    });
    expect(hasFirewallV2Changed(parsed, {})).toBe(false);
    expect(buildFirewallPatch(parsed, {})).toEqual({});
  });

  it("preserves per-stage scanner actions and unknown tokens untouched when toggling unrelated settings (P1-3, P1-4)", () => {
    const storedMcp = {
      scanning: {
        descriptions: "block",
        arguments: [
          "mcpsec",
          "prompt-injection",
          "pii:block",
          "secrets:block",
          "acme-pre-webhook",
          "pii:custom-experimental",
        ],
        results: [
          "prompt-injection",
          "pii:mask",
          "secrets:redact",
          "acme-post-webhook",
        ],
        shadow: true,
      },
    };

    const parsed = parseFirewallV2Form(storedMcp);
    expect(parsed.scanning.arguments.pii.action).toBe("block");
    expect(parsed.scanning.results.pii.action).toBe("mask");
    expect(parsed.scanning.arguments.secrets.action).toBe("block");
    expect(parsed.scanning.results.secrets.action).toBe("redact");
    expect(parsed.scanning.arguments.attachedChecks).toEqual([
      "acme-pre-webhook",
      "pii:custom-experimental",
    ]);
    expect(parsed.scanning.results.attachedChecks).toEqual(["acme-post-webhook"]);

    // Toggle ONLY Shadow mode -> arguments and results MUST remain verbatim!
    const toggledShadow = {
      ...parsed,
      scanning: { ...parsed.scanning, shadow: false },
    };
    const patch = buildFirewallPatch(toggledShadow, storedMcp);
    expect(patch).toEqual({
      scanning: {
        descriptions: "block",
        arguments: [
          "mcpsec",
          "prompt-injection",
          "pii:block",
          "secrets:block",
          "acme-pre-webhook",
          "pii:custom-experimental",
        ],
        results: [
          "prompt-injection",
          "pii:mask",
          "secrets:redact",
          "acme-post-webhook",
        ],
        shadow: false,
      },
    });
  });

  it("emits canonical PR #18902 scanner tokens when modified (never pii-detection:* or secret-detection:*)", () => {
    const parsed = parseFirewallV2Form({
      scanning: {
        arguments: ["pii-detection", "secret-detection"],
        results: ["injection"],
        shadow: true,
      },
    });
    const edited = {
      ...parsed,
      scanning: {
        ...parsed.scanning,
        arguments: {
          ...parsed.scanning.arguments,
          promptInjection: { enabled: true, rawToken: null, modified: true },
          mcpsec: { enabled: true, rawToken: null, modified: true },
          pii: { enabled: true, action: "hash", rawToken: null, modified: true },
          secrets: {
            enabled: true,
            action: "redact",
            rawToken: null,
            modified: true,
          },
          attachedChecks: ["acme-webhook"],
        },
        results: {
          ...parsed.scanning.results,
          promptInjection: { enabled: true, rawToken: null, modified: true },
          pii: { enabled: true, action: "redact", rawToken: null, modified: true },
          secrets: {
            enabled: true,
            action: "block",
            rawToken: null,
            modified: true,
          },
        },
      },
    };
    const patch = buildFirewallPatch(edited, {});
    expect(patch.scanning).toEqual({
      descriptions: "warn",
      arguments: [
        "mcpsec",
        "prompt-injection",
        "pii:hash",
        "secrets:redact",
        "acme-webhook",
      ],
      results: ["prompt-injection", "pii:redact", "secrets:block"],
      shadow: true,
    });
  });

  it("omits policy.default_tier when unchanged from defaults (P2-6) and matches admin schema strictly", () => {
    const parsed = parseFirewallV2Form({});
    const withOneRule = {
      ...parsed,
      policy: {
        ...parsed.policy,
        rules: [
          {
            id: "r1",
            tools: ["gmail__send_*"],
            servers: ["gmail"],
            env: ["prod"],
            when: '!args.to.endsWith("@acme.com")',
            action: "approve",
            reason: "External recipient",
            shadow: false,
          },
        ],
      },
    };

    const patch = buildFirewallPatch(withOneRule, {});
    expect(patch.policy.default_tier).toBeUndefined();
    expect(Object.keys(patch.policy)).toEqual(["rules", "combos"]);
    for (const k of Object.keys(patch.policy)) {
      expect(allowedKeys("MCPPolicyConfig")).toContain(k);
    }
    for (const k of Object.keys(patch.policy.rules[0])) {
      expect(allowedKeys("MCPPolicyRule")).toContain(k);
    }
    for (const k of Object.keys(patch.policy.rules[0].match)) {
      expect(allowedKeys("MCPPolicyMatch")).toContain(k);
    }

    // Changing one tier emits ONLY that tier key.
    const withDestructiveDeny = {
      ...withOneRule,
      policy: {
        ...withOneRule.policy,
        defaultTier: {
          ...withOneRule.policy.defaultTier,
          destructive: "deny",
        },
      },
    };
    const patch2 = buildFirewallPatch(withDestructiveDeny, {});
    expect(patch2.policy.default_tier).toEqual({ destructive: "deny" });

    // Reverting a stored tier key back to default emits null to unpin it.
    const storedWithTier = { policy: { default_tier: { destructive: "deny" } } };
    const parsedStored = parseFirewallV2Form(storedWithTier);
    const reverted = {
      ...parsedStored,
      policy: {
        ...parsedStored.policy,
        defaultTier: {
          ...parsedStored.policy.defaultTier,
          destructive: "approve",
        },
      },
    };
    expect(buildFirewallPatch(reverted, storedWithTier)).toEqual({
      policy: { default_tier: null, rules: [], combos: [] },
    });
  });

  it("preserves empty-string root JSON pointer and validates RFC 6901 escapes (P2-4)", () => {
    const stored = {
      shaping: {
        per_tool: {
          "*": { budget_bytes: 4096, project: ["", "/items", "/a~1b/c~0d"] },
        },
      },
    };
    const parsed = parseFirewallV2Form(stored);
    expect(parsed.shaping.defaultProject).toEqual(["", "/items", "/a~1b/c~0d"]);
    expect(buildFirewallPatch(parsed, stored)).toEqual({});

    expect(validateJsonPointer("")).toBe("");
    expect(validateJsonPointer("/items")).toBe("");
    expect(validateJsonPointer("/a~0b/c~1d")).toBe("");
    expect(validateJsonPointer("items")).toMatch(/start with "\/"/);
    expect(validateJsonPointer("/bad~2escape")).toMatch(/invalid "~" escape/i);
    expect(validateJsonPointer("/trailing~")).toMatch(/invalid "~" escape/i);
    expect(validateJsonPointers(["", "/valid~0"])).toBe("");
  });

  it("emits RFC 7386 tombstones for shaping deletions and legacy guardrails merge patch (P1-1)", () => {
    const stored = {
      shaping: {
        per_tool: {
          "*": { budget_bytes: 4096 },
          "github__get_*": { budget_bytes: 2048 },
        },
      },
    };
    const parsed = parseFirewallV2Form(stored);
    const removedOverride = {
      ...parsed,
      shaping: { ...parsed.shaping, overrides: [] },
    };
    expect(buildFirewallPatch(removedOverride, stored)).toEqual({
      shaping: {
        per_tool: {
          "*": { budget_bytes: 4096 },
          "github__get_*": null,
        },
      },
    });

    const clearedAll = {
      ...parsed,
      shaping: { defaultBudgetBytes: "", defaultProject: [], overrides: [] },
    };
    expect(buildFirewallPatch(clearedAll, stored)).toEqual({ shaping: null });

    // Guardrails merge patch deletes removed tool_rate_limits and legacy unknown keys.
    const storedGuardrails = {
      enabled: true,
      blocked_tools: ["shell"],
      tool_rate_limits: { github__search: 10, slack__post: 5 },
      custom_patterns: ["(?i)password"],
    };
    const form = parseGuardrailsForm({ guardrails: storedGuardrails });
    expect(hasGuardrailsChanged(form, { guardrails: storedGuardrails })).toBe(
      false,
    );
    const mergePatch = buildGuardrailsMergePatch(
      { ...form, validateOutputs: true, toolRateLimits: { github__search: 10 } },
      storedGuardrails,
    );
    expect(mergePatch).toEqual({
      custom_patterns: null,
      enabled: true,
      blocked_tools: ["shell"],
      allowed_servers: [],
      validate_inputs: false,
      validate_outputs: true,
      tool_rate_limits: {
        github__search: 10,
        slack__post: null,
      },
    });
    const standalone = buildGuardrailsPayload({ ...form, validateOutputs: true });
    for (const k of Object.keys(standalone)) {
      expect(allowedKeys("MCPGuardrailOrgConfig")).toContain(k);
    }
  });

  it("validates policy when expressions matching PR #18902 expr.go grammar (P2-3)", () => {
    expect(validatePolicyWhenExpr("")).toBe("");
    expect(validatePolicyWhenExpr('!args.to.endsWith("@acme.com")')).toBe("");
    expect(
      validatePolicyWhenExpr(
        'env == "prod" && len(args.recipients) > 5 || server in ["gmail", "slack"]',
      ),
    ).toBe("");
    expect(
      validatePolicyWhenExpr(
        'not (args.path matches "/etc/*") and args.domain.lower().trim() == "acme.com"',
      ),
    ).toBe("");
    expect(validatePolicyWhenExpr("args.items[0].name contains 'prod'")).toBe(
      "",
    );

    expect(validatePolicyWhenExpr('args.to = "x"')).toMatch(/==/);
    expect(validatePolicyWhenExpr("args.a & args.b")).toMatch(/&&/);
    expect(validatePolicyWhenExpr('args.to == "unterminated')).toMatch(
      /Unterminated string/i,
    );
    expect(validatePolicyWhenExpr('(args.to == "a"')).toMatch(/\)/);
    expect(validatePolicyWhenExpr("eval(args.x)")).toMatch(
      /Unsupported function/i,
    );
    expect(validatePolicyWhenExpr("len()")).toMatch(/1 argument/i);
    expect(validatePolicyWhenExpr('args.to.regex(".*")')).toMatch(
      /Unsupported method/i,
    );
    expect(validatePolicyWhenExpr('args.to.endsWith("a", "b")')).toMatch(
      /1 argument/i,
    );
    expect(validatePolicyWhenExpr("a".repeat(4097))).toMatch(/maximum length/i);
  });

  it("validates budgets with upper bound (P2-5), org check names (P1-5), rules, and combos", () => {
    expect(validateBudgetBytes("")).toBe("");
    expect(validateBudgetBytes("4096")).toBe("");
    expect(validateBudgetBytes(String(MAX_BUDGET_BYTES_DEFAULT))).toBe("");
    expect(validateBudgetBytes(String(MAX_BUDGET_BYTES_DEFAULT + 1))).toMatch(
      /must not exceed/i,
    );
    expect(validateBudgetBytes("5000", 4096)).toMatch(/must not exceed/i);
    expect(validateBudgetBytes("0")).not.toBe("");
    expect(validateBudgetBytes("-5")).not.toBe("");
    expect(validateBudgetBytes("12.5")).not.toBe("");

    expect(validateOrgCheckName("acme-mcp-webhook")).toBe("");
    expect(validateOrgCheckName("finance.policy_v2")).toBe("");
    expect(validateOrgCheckName("https://evil.example.com/hook")).toMatch(
      /not a URL/i,
    );
    expect(validateOrgCheckName("user@acme.com")).toMatch(/not a URL/i);
    expect(validateOrgCheckName("hook?token=secret")).toMatch(/not a URL/i);
    expect(validateOrgCheckName("pii:block")).toMatch(/built-in scanner/i);
    expect(validateOrgCheckName("webhook:override:https://x")).toMatch(
      /not a URL|built-in/i,
    );

    expect(
      validatePolicyRuleDraft(
        { id: "r1", tools: ["github__delete_*"], action: "deny" },
        ["r1"],
      ),
    ).toMatch(/already exists/);
    expect(
      validatePolicyRuleDraft(
        {
          id: "r2",
          tools: ["gmail__send_*"],
          action: "deny",
          when: 'args.to = "x"',
        },
        [],
      ),
    ).toMatch(/Invalid condition/i);

    expect(
      validatePolicyComboDraft(
        { id: "c1", first: "a__read_*", second: "b__post_*", action: "deny" },
        ["c1"],
      ),
    ).toMatch(/already exists/);

    const checks = extractOrgGuardrailChecks({
      checks: {
        "acme-webhook": {
          enabled: true,
          config: { type: "webhook", url: "https://fw.acme.com/hook" },
        },
        "no-pricing-leak": {
          enabled: false,
          config: { provider: "futureagi", condition: "No external pricing" },
        },
      },
    });
    expect(checks).toEqual([
      { name: "acme-webhook", enabled: true, kind: "webhook", action: "" },
      { name: "no-pricing-leak", enabled: false, kind: "futureagi", action: "" },
    ]);

    expect(formatBytesLabel("512")).toBe("512 B");
    expect(formatBytesLabel("65536")).toBe("64 KB");
    expect(formatBytesLabel("10485760")).toBe("10.0 MB");
  });
});
