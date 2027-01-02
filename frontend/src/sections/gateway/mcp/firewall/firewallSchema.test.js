import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, it, expect } from "vitest";
import {
  DEFAULT_TIER_DEFAULTS,
  FLOW_CONTROL_DEFAULTS,
  MAX_BUDGET_BYTES_DEFAULT,
  SCANNING_DEFAULTS,
  applyMcpMergePatch,
  buildFirewallPatch,
  buildGuardrailsMergePatch,
  buildGuardrailsPayload,
  classifyScannerToken,
  deriveStageState,
  extractOrgGuardrailChecks,
  findDisabledBuiltinOrgCheck,
  formatBytesLabel,
  hasFirewallV2Changed,
  hasGuardrailsChanged,
  parseFirewallV2Form,
  parseGuardrailsForm,
  updateStageBuiltinToken,
  validateAttachableOrgCheck,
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
  it("applies exact config_mcp.go defaults and marks unset sections unconfigured (P2-C)", () => {
    const parsed = parseFirewallV2Form({});
    expect(parsed.scanning.configured).toBe(false);
    expect(parsed.scanning.descriptions).toBe(SCANNING_DEFAULTS.descriptions);
    expect(parsed.scanning.shadow).toBe(SCANNING_DEFAULTS.shadow);
    expect(parsed.scanning.argumentsTokens).toEqual([]);
    expect(parsed.scanning.resultsTokens).toEqual([]);
    expect(parsed.policy.defaultTierEnabled).toBe(false);
    expect(parsed.policy.defaultTier).toEqual(DEFAULT_TIER_DEFAULTS);
    expect(parsed.policy.rules).toEqual([]);
    expect(parsed.policy.combos).toEqual([]);
    expect(parsed.flowControl).toEqual({
      configured: false,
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

  it("preserves exact token array order, duplicates, and non-engine spellings (P1-3, P2-B)", () => {
    const storedMcp = {
      scanning: {
        descriptions: "block",
        arguments: ["my-hook", "pii:mask", "pii:block", "prompt_injection"],
        results: ["acme-post-hook", "pii:redact", "secrets:block"],
        shadow: true,
      },
    };

    // Only exact engine spellings are classified as built-ins; prompt_injection stays custom.
    expect(classifyScannerToken("prompt-injection").kind).toBe("promptInjection");
    expect(classifyScannerToken("injection").kind).toBe("promptInjection");
    expect(classifyScannerToken("prompt_injection").kind).toBe("custom");
    expect(classifyScannerToken("pii-detector").kind).toBe("custom");
    expect(classifyScannerToken("secret").kind).toBe("custom");

    const parsed = parseFirewallV2Form(storedMcp);
    // Toggle ONLY shadow mode -> preserves exact order & duplicates verbatim!
    const toggledShadow = {
      ...parsed,
      scanning: { ...parsed.scanning, shadow: false },
    };
    expect(buildFirewallPatch(toggledShadow, storedMcp)).toEqual({
      scanning: {
        descriptions: "block",
        arguments: ["my-hook", "pii:mask", "pii:block", "prompt_injection"],
        results: ["acme-post-hook", "pii:redact", "secrets:block"],
        shadow: false,
      },
    });

    // Updating ONLY secrets on arguments appends without reordering earlier tokens.
    const nextArgs = updateStageBuiltinToken(
      parsed.scanning.argumentsTokens,
      "secrets",
      { enabled: true, action: "redact" },
    );
    expect(nextArgs).toEqual([
      "my-hook",
      "pii:mask",
      "pii:block",
      "prompt_injection",
      "secrets:redact",
    ]);

    // Updating PII replaces in place at first PII position, preserving my-hook before it.
    const nextPiiArgs = updateStageBuiltinToken(
      parsed.scanning.argumentsTokens,
      "pii",
      { enabled: true, action: "hash" },
    );
    expect(nextPiiArgs).toEqual(["my-hook", "pii:hash", "prompt_injection"]);
    expect(deriveStageState(nextPiiArgs).pii).toEqual({
      enabled: true,
      action: "hash",
    });
  });

  it("never deletes policy.default_tier when adding rules or reverting a tier to its default (P1-1)", () => {
    const storedWithDefaultTiers = {
      policy: {
        default_tier: {
          read_only: "allow",
          undeclared: "approve",
          destructive: "approve",
          destructive_prod: "deny",
        },
        rules: [],
        combos: [],
      },
    };

    const parsed = parseFirewallV2Form(storedWithDefaultTiers);
    expect(parsed.policy.defaultTierEnabled).toBe(true);

    // (a) Adding an unrelated rule keeps all 4 default_tier values verbatim!
    const withRule = {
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
    const rulePatch = buildFirewallPatch(withRule, storedWithDefaultTiers);
    expect(rulePatch.policy.default_tier).toEqual({
      read_only: "allow",
      undeclared: "approve",
      destructive: "approve",
      destructive_prod: "deny",
    });

    // (b) Changing destructive to deny and back to approve keeps all 4 keys!
    const storedDestructiveDeny = {
      policy: {
        default_tier: {
          read_only: "allow",
          undeclared: "approve",
          destructive: "deny",
          destructive_prod: "deny",
        },
      },
    };
    const parsedDeny = parseFirewallV2Form(storedDestructiveDeny);
    const backToApprove = {
      ...parsedDeny,
      policy: {
        ...parsedDeny.policy,
        defaultTier: {
          ...parsedDeny.policy.defaultTier,
          destructive: "approve",
        },
      },
    };
    expect(buildFirewallPatch(backToApprove, storedDestructiveDeny)).toEqual({
      policy: {
        default_tier: {
          read_only: "allow",
          undeclared: "approve",
          destructive: "approve",
          destructive_prod: "deny",
        },
        rules: [],
        combos: [],
      },
    });

    // (c) Only explicitly turning Default Risk Tiers OFF when previously stored emits null.
    const explicitlyOff = {
      ...parsed,
      policy: { ...parsed.policy, defaultTierEnabled: false },
    };
    expect(buildFirewallPatch(explicitlyOff, storedWithDefaultTiers)).toEqual({
      policy: {
        default_tier: null,
        rules: [],
        combos: [],
      },
    });

    // (d) When unset, adding a rule omits default_tier; enabling default tiers emits all 4 defaults.
    const emptyParsed = parseFirewallV2Form({});
    const emptyWithRule = {
      ...emptyParsed,
      policy: { ...emptyParsed.policy, rules: withRule.policy.rules },
    };
    const emptyRulePatch = buildFirewallPatch(emptyWithRule, {});
    expect(emptyRulePatch.policy.default_tier).toBeUndefined();
    for (const k of Object.keys(emptyRulePatch.policy)) {
      expect(allowedKeys("MCPPolicyConfig")).toContain(k);
    }

    const enabledDefaults = {
      ...emptyParsed,
      policy: { ...emptyParsed.policy, defaultTierEnabled: true },
    };
    expect(buildFirewallPatch(enabledDefaults, {})).toEqual({
      policy: {
        default_tier: {
          read_only: "allow",
          undeclared: "approve",
          destructive: "approve",
          destructive_prod: "deny",
        },
        rules: [],
        combos: [],
      },
    });
  });

  it("reads org guardrails via normalizeGuardrails (rules + checks), accepts only canonical check names, and matches disabled built-ins strictly by active token (P1-2, P2-1, P2-2)", () => {
    const checksFromRules = extractOrgGuardrailChecks({
      rules: [
        {
          name: "acme-rule-webhook",
          enabled: true,
          config: { type: "webhook", url: "https://fw.acme.com/hook" },
        },
        {
          name: "pii-detector",
          enabled: false,
          action: "block",
        },
      ],
    });
    expect(checksFromRules).toEqual([
      {
        name: "acme-rule-webhook",
        enabled: true,
        kind: "webhook",
        action: "block",
      },
      {
        name: "pii-detection",
        enabled: false,
        kind: "guardrail",
        action: "block",
      },
    ]);

    expect(
      validateAttachableOrgCheck("acme-rule-webhook", checksFromRules),
    ).toBe("");
    // P2-1: legacy alias (pii-detector) is NOT accepted; only canonical c.name.
    expect(
      validateAttachableOrgCheck("pii-detector", checksFromRules),
    ).toMatch(/not found in this organization's Guardrails/i);
    expect(
      validateAttachableOrgCheck("typo-unknown-check", checksFromRules),
    ).toMatch(/not found in this organization's Guardrails/i);

    // P2-2: matches wiring_mcp_scan.go:221 exact token lookup — warns ONLY when an
    // active token exactly equals the disabled org check's canonical name.
    expect(
      findDisabledBuiltinOrgCheck(checksFromRules, "pii", ["pii-detection"])
        ?.name,
    ).toBe("pii-detection");
    expect(
      findDisabledBuiltinOrgCheck(checksFromRules, "pii", ["pii:block"]),
    ).toBeNull();
    expect(
      findDisabledBuiltinOrgCheck(checksFromRules, "pii", []),
    ).toBeNull();
    expect(
      findDisabledBuiltinOrgCheck(checksFromRules, "secrets", ["secrets"]),
    ).toBeNull();
  });

  it("applies RFC 7386 merge patches cleanly when advancing save baselines", () => {
    const base = {
      policy: {
        default_tier: {
          read_only: "allow",
          undeclared: "approve",
          destructive: "approve",
          destructive_prod: "deny",
        },
        rules: [],
        combos: [],
      },
      shaping: {
        per_tool: {
          "*": { budget_bytes: 16384 },
          "gmail__*": { budget_bytes: 4096 },
        },
      },
      guardrails: {
        enabled: true,
        custom_patterns: ["legacy"],
        tool_rate_limits: { shell: 5, email: 10 },
      },
    };
    const merged = applyMcpMergePatch(base, {
      policy: { default_tier: null, rules: [], combos: [] },
      shaping: { per_tool: { "gmail__*": null } },
      guardrails: {
        custom_patterns: null,
        tool_rate_limits: { shell: null, email: 10 },
      },
    });
    expect(merged.policy.default_tier).toBeUndefined();
    expect(merged.shaping.per_tool).toEqual({ "*": { budget_bytes: 16384 } });
    expect(merged.guardrails.custom_patterns).toBeUndefined();
    expect(merged.guardrails.tool_rate_limits).toEqual({ email: 10 });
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
    expect(
      buildGuardrailsMergePatch(
        {
          ...form,
          validateOutputs: true,
          toolRateLimits: { github__search: 10 },
        },
        storedGuardrails,
      ),
    ).toEqual({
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

  it("validates policy when expressions with Unicode identifiers and UTF-8 byte length (P2-3, P2-E)", () => {
    expect(validatePolicyWhenExpr("")).toBe("");
    expect(validatePolicyWhenExpr('!args.to.endsWith("@acme.com")')).toBe("");
    expect(validatePolicyWhenExpr('args.résumé == "ok" && args.名前 == "太郎"')).toBe(
      "",
    );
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

    expect(validatePolicyWhenExpr('args.to = "x"')).toMatch(/==/);
    expect(validatePolicyWhenExpr("eval(args.x)")).toMatch(
      /Unsupported function/i,
    );
    expect(validatePolicyWhenExpr('args.to.regex(".*")')).toMatch(
      /Unsupported method/i,
    );
    // 2000 3-byte UTF-8 chars has .length < 4096 but UTF-8 byte length 6000 > 4096.
    expect(validatePolicyWhenExpr(`args.x == "${"あ".repeat(2000)}"`)).toMatch(
      /maximum length \(4096 bytes\)/i,
    );
  });

  it("enforces 8 MiB budget default ceiling (P2-D), check name syntax, rules, and combos", () => {
    expect(MAX_BUDGET_BYTES_DEFAULT).toBe(8 * 1024 * 1024);
    expect(validateBudgetBytes("8388608")).toBe("");
    expect(validateBudgetBytes("8388609")).toMatch(/must not exceed/i);
    expect(validateBudgetBytes("5000", 4096)).toMatch(/must not exceed/i);
    expect(validateBudgetBytes("0")).not.toBe("");

    expect(validateOrgCheckName("acme-mcp-webhook")).toBe("");
    expect(validateOrgCheckName("https://evil.example.com/hook")).toMatch(
      /not a URL/i,
    );
    expect(validateOrgCheckName("pii:block")).toMatch(/built-in scanner/i);

    expect(
      validatePolicyRuleDraft(
        { id: "r1", tools: ["github__delete_*"], action: "deny" },
        ["r1"],
      ),
    ).toMatch(/already exists/);
    expect(
      validatePolicyComboDraft(
        { id: "c1", first: "a__read_*", second: "b__post_*", action: "deny" },
        ["c1"],
      ),
    ).toMatch(/already exists/);

    expect(formatBytesLabel("8388608")).toBe("8.0 MB");
  });
});
