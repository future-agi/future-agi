import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, it, expect } from "vitest";
import {
  DEFAULT_TIER_DEFAULTS,
  FLOW_CONTROL_DEFAULTS,
  SCANNING_DEFAULTS,
  buildFirewallPatch,
  buildGuardrailsPayload,
  formatBytesLabel,
  hasFirewallV2Changed,
  hasGuardrailsChanged,
  parseFirewallV2Form,
  parseGuardrailsForm,
  validateBudgetBytes,
  validateJsonPointers,
  validatePolicyComboDraft,
  validatePolicyRuleDraft,
  validateWebhookUrl,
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
    expect(parsed.scanning.scanArguments).toBe(false);
    expect(parsed.scanning.scanResults).toBe(false);
    expect(parsed.scanning.pii.enabled).toBe(false);
    expect(parsed.scanning.secrets.enabled).toBe(false);
    expect(parsed.scanning.webhooks).toEqual([]);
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

  it("round-trips scanning, policy, flow_control, and shaping while preserving unknown tokens and match fields", () => {
    const storedMcp = {
      scanning: {
        descriptions: "block",
        arguments: [
          "prompt-injection",
          "pii-detection:mask",
          "secret-detection:redact",
          "webhook:override:https://fw.acme.com/hook",
          "custom-org-check",
        ],
        results: [
          "prompt-injection",
          "pii-detection:mask",
          "webhook:override:https://fw.acme.com/hook",
          "webhook:block:https://fw.acme.com/post-only",
          "futureagi:no-pricing-leak",
        ],
        shadow: false,
      },
      policy: {
        default_tier: {
          read_only: "allow",
          undeclared: "deny",
          destructive: "approve",
          destructive_prod: "deny",
        },
        rules: [
          {
            id: "external-email-approval",
            match: {
              tools: ["gmail__send_*"],
              servers: ["gmail"],
              agents: ["sales-bot"],
              steps: ["act"],
              env: ["prod"],
            },
            when: '!args.to.endsWith("@acme.com")',
            action: "approve",
            reason: "External recipient requires review",
            shadow: true,
          },
        ],
        combos: [
          {
            id: "no-mail-to-slack",
            sequence: ["gmail__read_*", "slack__post_*"],
            within: "run",
            action: "deny",
          },
        ],
      },
      flow_control: {
        mode: "enforce",
        on_egress_after_taint: "deny",
      },
      shaping: {
        per_tool: {
          "*": { budget_bytes: 32768, project: ["/items"] },
          "github/*": { budget_bytes: 8192 },
        },
      },
    };

    const parsed = parseFirewallV2Form(storedMcp);
    expect(parsed.scanning.descriptions).toBe("block");
    expect(parsed.scanning.shadow).toBe(false);
    expect(parsed.scanning.promptInjectionMode).toBe("block");
    expect(parsed.scanning.scanArguments).toBe(true);
    expect(parsed.scanning.scanResults).toBe(true);
    expect(parsed.scanning.pii).toEqual({
      enabled: true,
      action: "mask",
      arguments: true,
      results: true,
    });
    expect(parsed.scanning.secrets).toEqual({
      enabled: true,
      action: "redact",
      arguments: true,
      results: false,
    });
    expect(parsed.scanning.webhooks).toEqual([
      {
        id: "override::https://fw.acme.com/hook",
        url: "https://fw.acme.com/hook",
        mode: "override",
        stage: "both",
      },
      {
        id: "block::https://fw.acme.com/post-only",
        url: "https://fw.acme.com/post-only",
        mode: "block",
        stage: "post",
      },
    ]);
    expect(parsed.scanning.extraArguments).toEqual(["custom-org-check"]);
    expect(parsed.scanning.extraResults).toEqual(["futureagi:no-pricing-leak"]);
    expect(parsed.policy.rules[0].extraMatch).toEqual({
      agents: ["sales-bot"],
      steps: ["act"],
    });
    expect(parsed.shaping).toEqual({
      defaultBudgetBytes: "32768",
      defaultProject: ["/items"],
      overrides: [{ tool: "github/*", budgetBytes: "8192", project: [] }],
    });

    // Unedited round-trip produces an empty diff.
    expect(buildFirewallPatch(parsed, storedMcp)).toEqual({});

    // Editing every section produces strictly schema-valid keys.
    const edited = {
      ...parsed,
      scanning: {
        ...parsed.scanning,
        pii: { ...parsed.scanning.pii, action: "hash" },
      },
      policy: {
        ...parsed.policy,
        defaultTier: { ...parsed.policy.defaultTier, undeclared: "approve" },
      },
      flowControl: {
        mode: "shadow",
        onEgressAfterTaint: "approve",
      },
      shaping: {
        defaultBudgetBytes: "65536",
        defaultProject: ["/items", "/summary"],
        overrides: [],
      },
    };

    const patch = buildFirewallPatch(edited, storedMcp);
    expect(Object.keys(patch).sort()).toEqual([
      "flow_control",
      "policy",
      "scanning",
      "shaping",
    ]);

    // Check strict alignment with agentcc-admin.schema.json additionalProperties:false
    for (const k of Object.keys(patch.scanning)) {
      expect(allowedKeys("MCPScanningConfig")).toContain(k);
    }
    for (const k of Object.keys(patch.policy)) {
      expect(allowedKeys("MCPPolicyConfig")).toContain(k);
    }
    for (const k of Object.keys(patch.policy.default_tier)) {
      expect(allowedKeys("MCPPolicyDefaultTier")).toContain(k);
    }
    for (const k of Object.keys(patch.policy.rules[0])) {
      expect(allowedKeys("MCPPolicyRule")).toContain(k);
    }
    for (const k of Object.keys(patch.policy.rules[0].match)) {
      expect(allowedKeys("MCPPolicyMatch")).toContain(k);
    }
    for (const k of Object.keys(patch.policy.combos[0])) {
      expect(allowedKeys("MCPPolicyCombo")).toContain(k);
    }
    for (const k of Object.keys(patch.flow_control)) {
      expect(allowedKeys("MCPFlowControlConfig")).toContain(k);
    }
    for (const k of Object.keys(patch.shaping)) {
      expect(allowedKeys("MCPShapingConfig")).toContain(k);
    }
    for (const k of Object.keys(patch.shaping.per_tool["*"])) {
      expect(allowedKeys("MCPShapingToolConfig")).toContain(k);
    }

    // Extra tokens and preserved match fields remain intact.
    expect(patch.scanning.arguments).toContain("pii-detection:hash");
    expect(patch.scanning.arguments).toContain("custom-org-check");
    expect(patch.scanning.results).toContain("futureagi:no-pricing-leak");
    expect(patch.policy.rules[0].match.agents).toEqual(["sales-bot"]);
    expect(patch.policy.rules[0].match.steps).toEqual(["act"]);
    // Removed per-tool override emits RFC 7386 null tombstone.
    expect(patch.shaping.per_tool["github/*"]).toBeNull();
    expect(patch.shaping.per_tool["*"]).toEqual({
      budget_bytes: 65536,
      project: ["/items", "/summary"],
    });
  });

  it("emits shaping: null when all stored shaping rules are removed", () => {
    const stored = {
      shaping: { per_tool: { "*": { budget_bytes: 4096 } } },
    };
    const parsed = parseFirewallV2Form(stored);
    const cleared = {
      ...parsed,
      shaping: { defaultBudgetBytes: "", defaultProject: [], overrides: [] },
    };
    expect(buildFirewallPatch(cleared, stored)).toEqual({ shaping: null });
  });

  it("keeps legacy guardrails payload strictly to MCPGuardrailOrgConfig keys", () => {
    const stored = {
      guardrails: {
        enabled: true,
        blocked_tools: ["shell"],
        custom_patterns: ["legacy"],
      },
    };
    const form = parseGuardrailsForm(stored);
    expect(hasGuardrailsChanged(form, stored)).toBe(false);
    const payload = buildGuardrailsPayload({ ...form, validateOutputs: true });
    for (const key of Object.keys(payload)) {
      expect(allowedKeys("MCPGuardrailOrgConfig")).toContain(key);
    }
    expect(payload).toEqual({
      enabled: true,
      blocked_tools: ["shell"],
      allowed_servers: [],
      validate_inputs: false,
      validate_outputs: true,
      tool_rate_limits: {},
    });
  });

  it("validates budgets, JSON pointers, webhook URLs, policy rules, and combos", () => {
    expect(validateBudgetBytes("")).toBe("");
    expect(validateBudgetBytes("4096")).toBe("");
    expect(validateBudgetBytes("0")).not.toBe("");
    expect(validateBudgetBytes("-5")).not.toBe("");
    expect(validateBudgetBytes("12.5")).not.toBe("");

    expect(validateJsonPointers(["/items", "/a/b"])).toBe("");
    expect(validateJsonPointers(["items"])).toMatch(/start with "\/"/);

    expect(validateWebhookUrl("https://guard.acme.com/hook")).toBe("");
    expect(validateWebhookUrl("http://guard.internal/hook")).toBe("");
    expect(validateWebhookUrl("ftp://guard.acme.com/hook")).not.toBe("");
    expect(validateWebhookUrl("not-a-url")).not.toBe("");
    expect(validateWebhookUrl("https://guard.acme.com/bad url")).not.toBe("");
    expect(validateWebhookUrl("https://guard.acme.com/\u0000")).not.toBe("");

    expect(
      validatePolicyRuleDraft(
        { id: "r1", tools: ["github/*"], action: "deny" },
        ["r1"],
      ),
    ).toMatch(/already exists/);
    expect(
      validatePolicyRuleDraft({ id: "r2", tools: [], action: "deny" }, []),
    ).toMatch(/tool glob/);

    expect(
      validatePolicyComboDraft(
        { id: "c1", first: "a/*", second: "b/*", action: "deny" },
        ["c1"],
      ),
    ).toMatch(/already exists/);
    expect(
      validatePolicyComboDraft(
        { id: "c2", first: "a/*", second: "", action: "deny" },
        [],
      ),
    ).toMatch(/first and second/);

    expect(formatBytesLabel("512")).toBe("512 B");
    expect(formatBytesLabel("65536")).toBe("64 KB");
    expect(formatBytesLabel("2097152")).toBe("2.0 MB");
  });
});
