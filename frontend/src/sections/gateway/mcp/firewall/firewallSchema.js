// Pure schema parsing, validation, and RFC 7386 merge-patch builders aligned 1:1
// with agentcc-gateway/internal/tenant/config_mcp.go, PR #18902
// (cmd/agentcc/wiring_mcp_scan.go, internal/mcp/policy/engine.go, expr.go),
// agentcc-gateway/internal/mcp/client.go, and
// api_contracts/gateway/agentcc-admin.schema.json (MCPOrgConfig).
import { normalizeGuardrails } from "../../guardrails/catalog/rule-model";

export const SCAN_DESCRIPTION_MODES = ["off", "warn", "block"];
export const PII_ACTIONS = ["block", "redact", "mask", "hash"];
export const SECRET_ACTIONS = ["redact", "block"];
export const POLICY_ACTIONS = ["allow", "approve", "deny"];
export const COMBO_ACTIONS = ["deny", "approve"];
export const POLICY_ENVS = ["prod", "staging", "dev"];
export const FLOW_MODES = ["off", "shadow", "enforce"];
export const FLOW_EGRESS_ACTIONS = ["approve", "deny"];
export const CHECK_STAGES = ["pre", "post", "both"];

// Pinned gateway defaults (agentcc-gateway/internal/tenant/config_mcp_test.go).
export const SCANNING_DEFAULTS = Object.freeze({
  descriptions: "warn",
  shadow: true,
});

export const FLOW_CONTROL_DEFAULTS = Object.freeze({
  mode: "shadow",
  on_egress_after_taint: "approve",
});

export const DEFAULT_TIER_DEFAULTS = Object.freeze({
  read_only: "allow",
  undeclared: "approve",
  destructive: "approve",
  destructive_prod: "deny",
});

// Matches agentcc-gateway/internal/mcp/client.go:193 default ceiling (8 MiB, P2-D).
export const MAX_BUDGET_BYTES_DEFAULT = 8 * 1024 * 1024;

const GUARDRAIL_ALLOWED_KEYS = new Set([
  "enabled",
  "blocked_tools",
  "allowed_servers",
  "validate_inputs",
  "validate_outputs",
  "tool_rate_limits",
]);

const ORG_CHECK_NAME_RE = /^[a-zA-Z0-9._-]{1,64}$/;
const RESERVED_SCANNER_EXACT = new Set([
  "mcpsec",
  "toolguard",
  "prompt-injection",
  "injection",
  "pii",
  "pii-detection",
  "secrets",
  "secret-detection",
]);
const RESERVED_SCANNER_PREFIXES = [
  "pii:",
  "pii-detection:",
  "secrets:",
  "secret-detection:",
  "webhook:",
];

// Mirrors agentcc-gateway/internal/mcp/policy/expr.go constants and grammar.
const MAX_EXPR_BYTES = 4096;
const MAX_EXPR_TOKENS = 256;
const MAX_EXPR_AST_DEPTH = 32;
const INFIX_CMP_IDENTS = new Set([
  "in",
  "contains",
  "startsWith",
  "starts_with",
  "endsWith",
  "ends_with",
  "matches",
]);
const EXPR_METHODS_1_ARG = new Set([
  "endsWith",
  "ends_with",
  "startsWith",
  "starts_with",
  "contains",
  "includes",
  "matches",
]);
const EXPR_METHODS_0_ARGS = new Set([
  "toLowerCase",
  "lower",
  "toUpperCase",
  "upper",
  "trim",
]);

const UNICODE_LETTER_RE = /\p{L}/u;
const UNICODE_DIGIT_RE = /\p{Nd}/u;
const UTF8_ENCODER = new TextEncoder();

function isRecord(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function asStringArray(value) {
  if (!Array.isArray(value)) return [];
  return value.filter((item) => typeof item === "string" && item.trim() !== "");
}

// Preserves "" (the RFC 6901 empty-string root JSON pointer).
function asPointerArray(value) {
  if (!Array.isArray(value)) return [];
  return value.filter((item) => typeof item === "string");
}

function pickEnum(value, allowed, fallback) {
  return typeof value === "string" && allowed.includes(value)
    ? value
    : fallback;
}

function hasControlChars(text) {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

export function isReservedScannerName(rawName) {
  const lower = String(rawName || "").trim().toLowerCase();
  return (
    RESERVED_SCANNER_EXACT.has(lower) ||
    RESERVED_SCANNER_PREFIXES.some((prefix) => lower.startsWith(prefix))
  );
}

// Exact engine token classification (P2-B): recognizes ONLY the exact engine
// spellings from wiring_mcp_scan.go + legacy pii-detection / secret-detection.
export function classifyScannerToken(rawToken) {
  const token = String(rawToken || "").trim();
  const lower = token.toLowerCase();

  if (lower === "mcpsec" || lower === "toolguard") {
    return { kind: "mcpsec" };
  }
  if (lower === "prompt-injection" || lower === "injection") {
    return { kind: "promptInjection" };
  }
  if (lower === "pii" || lower === "pii-detection") {
    return { kind: "pii", action: "block" };
  }
  if (lower.startsWith("pii:") || lower.startsWith("pii-detection:")) {
    const suffix = lower.slice(lower.indexOf(":") + 1);
    if (PII_ACTIONS.includes(suffix)) {
      return { kind: "pii", action: suffix };
    }
    return { kind: "custom" };
  }
  if (lower === "secrets" || lower === "secret-detection") {
    return { kind: "secrets", action: "block" };
  }
  if (lower.startsWith("secrets:") || lower.startsWith("secret-detection:")) {
    const suffix = lower.slice(lower.indexOf(":") + 1);
    if (suffix === "block") {
      return { kind: "secrets", action: "block" };
    }
    if (suffix === "redact" || (lower.startsWith("secrets:") && suffix === "mask")) {
      return { kind: "secrets", action: "redact" };
    }
    return { kind: "custom" };
  }
  return { kind: "custom" };
}

// Derives UI shield state from a stage's exact ordered token array without
// mutating, reordering, or dropping duplicates (P2-B).
export function deriveStageState(tokens) {
  const state = {
    promptInjection: { enabled: false },
    mcpsec: { enabled: false },
    pii: { enabled: false, action: "redact" },
    secrets: { enabled: false, action: "redact" },
    attachedChecks: [],
  };

  for (const raw of asStringArray(tokens)) {
    const token = raw.trim();
    const info = classifyScannerToken(token);
    if (info.kind === "mcpsec") {
      state.mcpsec.enabled = true;
    } else if (info.kind === "promptInjection") {
      state.promptInjection.enabled = true;
    } else if (info.kind === "pii") {
      if (!state.pii.enabled) {
        state.pii = { enabled: true, action: info.action };
      }
    } else if (info.kind === "secrets") {
      if (!state.secrets.enabled) {
        state.secrets = { enabled: true, action: info.action };
      }
    } else if (!state.attachedChecks.includes(token)) {
      state.attachedChecks.push(token);
    }
  }

  return state;
}

// Updates a single built-in shield in place inside a stage's token array while
// preserving every other token's exact order, spelling, and duplicates (P2-B).
export function updateStageBuiltinToken(tokens, kind, { enabled, action }) {
  const list = asStringArray(tokens).map((t) => t.trim());
  const canonical =
    kind === "mcpsec"
      ? "mcpsec"
      : kind === "promptInjection"
        ? "prompt-injection"
        : kind === "pii"
          ? `pii:${pickEnum(action, PII_ACTIONS, "block")}`
          : `secrets:${pickEnum(action, SECRET_ACTIONS, "redact")}`;

  if (!enabled) {
    return list.filter((tok) => classifyScannerToken(tok).kind !== kind);
  }

  let replacedFirst = false;
  const next = [];
  for (const tok of list) {
    if (classifyScannerToken(tok).kind === kind) {
      if (!replacedFirst) {
        next.push(canonical);
        replacedFirst = true;
      }
    } else {
      next.push(tok);
    }
  }
  if (!replacedFirst) {
    next.push(canonical);
  }
  return next;
}

export function attachStageCheckToken(tokens, checkName) {
  const name = String(checkName || "").trim();
  const list = asStringArray(tokens).map((t) => t.trim());
  if (!name || list.includes(name)) return list;
  return [...list, name];
}

export function removeStageCheckToken(tokens, checkName) {
  const name = String(checkName || "").trim();
  return asStringArray(tokens)
    .map((t) => t.trim())
    .filter((tok) => tok !== name);
}

// Extracts all org guardrail checks via normalizeGuardrails() so modern
// guardrails.rules, checks lists, and legacy checks maps are all supported (P1-2).
export function extractOrgGuardrailChecks(guardrailsConfig) {
  if (!isRecord(guardrailsConfig)) return [];
  const normalized = normalizeGuardrails(guardrailsConfig);
  const checksMap = isRecord(normalized?.checks) ? normalized.checks : {};

  return Object.entries(checksMap)
    .filter(
      ([name, check]) =>
        typeof name === "string" && name.trim() !== "" && isRecord(check),
    )
    .map(([catalogName, check]) => {
      const cfg = isRecord(check.config) ? check.config : {};
      const type = String(cfg.type || cfg.provider || "").toLowerCase();
      const isWebhook =
        type === "webhook" ||
        (typeof cfg.url === "string" && cfg.url.trim() !== "");
      const isFutureAGI =
        type === "futureagi" ||
        ["condition", "rule", "prompt", "criteria"].some(
          (k) => typeof cfg[k] === "string" && cfg[k].trim() !== "",
        );
      let kind = "guardrail";
      if (isWebhook) kind = "webhook";
      else if (isFutureAGI) kind = "futureagi";
      return {
        name: catalogName.trim(),
        enabled: check.enabled !== false,
        kind,
        action: typeof check.action === "string" ? check.action : "",
      };
    });
}

// P2-2: matches wiring_mcp_scan.go:221 exact lookup — triggers ONLY when an
// active MCP scanner token for shieldKind exactly matches a disabled org
// guardrail check's canonical name.
export function findDisabledBuiltinOrgCheck(
  orgChecks,
  shieldKind,
  activeTokens = [],
) {
  const disabledByName = new Map();
  (orgChecks || []).forEach((check) => {
    if (check && check.enabled === false && typeof check.name === "string") {
      disabledByName.set(check.name, check);
    }
  });
  if (disabledByName.size === 0) return null;

  for (const raw of asStringArray(activeTokens)) {
    const token = raw.trim();
    if (classifyScannerToken(token).kind !== shieldKind) continue;
    if (disabledByName.has(token)) {
      return disabledByName.get(token);
    }
  }
  return null;
}

export function mergeAttachedChecks(argNames, resultNames) {
  const byName = new Map();
  const upsert = (name, stage) => {
    const existing = byName.get(name);
    if (!existing) {
      byName.set(name, { name, stage });
    } else if (existing.stage !== stage) {
      existing.stage = "both";
    }
  };
  (argNames || []).forEach((n) => upsert(n, "pre"));
  (resultNames || []).forEach((n) => upsert(n, "post"));
  return Array.from(byName.values());
}

export function resolveMaxBudgetBytes(config, mcpStatus) {
  const candidates = [
    config?.mcp?.max_result_bytes,
    mcpStatus?.max_result_bytes,
  ];
  for (const val of candidates) {
    if (Number.isInteger(val) && val >= 1) {
      return Math.min(val, MAX_BUDGET_BYTES_DEFAULT);
    }
  }
  return MAX_BUDGET_BYTES_DEFAULT;
}

export function parseGuardrailsForm(mcpConfig) {
  const g = isRecord(mcpConfig?.guardrails) ? mcpConfig.guardrails : {};
  return {
    enabled: Boolean(g.enabled),
    blockedTools: Array.isArray(g.blocked_tools) ? g.blocked_tools : [],
    allowedServers: Array.isArray(g.allowed_servers) ? g.allowed_servers : [],
    validateInputs: Boolean(g.validate_inputs),
    validateOutputs: Boolean(g.validate_outputs),
    toolRateLimits: isRecord(g.tool_rate_limits) ? { ...g.tool_rate_limits } : {},
  };
}

export function parseFirewallV2Form(mcpConfig) {
  const mcp = isRecord(mcpConfig) ? mcpConfig : {};
  const hasStoredScanning = isRecord(mcp.scanning);
  const rawScanning = hasStoredScanning ? mcp.scanning : {};
  const hasStoredPolicy = isRecord(mcp.policy);
  const rawPolicy = hasStoredPolicy ? mcp.policy : {};
  const hasStoredDefaultTier = isRecord(rawPolicy.default_tier);
  const rawTier = hasStoredDefaultTier ? rawPolicy.default_tier : {};
  const hasStoredFlow = isRecord(mcp.flow_control);
  const rawFlow = hasStoredFlow ? mcp.flow_control : {};
  const rawShaping = isRecord(mcp.shaping) ? mcp.shaping : {};
  const rawPerTool = isRecord(rawShaping.per_tool) ? rawShaping.per_tool : {};

  const descriptions = pickEnum(
    rawScanning.descriptions,
    SCAN_DESCRIPTION_MODES,
    SCANNING_DEFAULTS.descriptions,
  );
  const shadow =
    typeof rawScanning.shadow === "boolean"
      ? rawScanning.shadow
      : SCANNING_DEFAULTS.shadow;

  const argTokens = asStringArray(rawScanning.arguments).map((t) => t.trim());
  const resTokens = asStringArray(rawScanning.results).map((t) => t.trim());

  const rules = Array.isArray(rawPolicy.rules)
    ? rawPolicy.rules
        .filter((rule) => isRecord(rule))
        .map((rule, index) => {
          const match = isRecord(rule.match) ? rule.match : {};
          const extraMatch = {};
          if (Array.isArray(match.agents) && match.agents.length > 0) {
            extraMatch.agents = match.agents;
          }
          if (Array.isArray(match.steps) && match.steps.length > 0) {
            extraMatch.steps = match.steps;
          }
          return {
            id:
              typeof rule.id === "string" && rule.id
                ? rule.id
                : `rule-${index + 1}`,
            tools: asStringArray(match.tools),
            servers: asStringArray(match.servers),
            env: asStringArray(match.env).filter((e) => POLICY_ENVS.includes(e)),
            when: typeof rule.when === "string" ? rule.when : "",
            action: pickEnum(rule.action, POLICY_ACTIONS, "approve"),
            reason: typeof rule.reason === "string" ? rule.reason : "",
            shadow: Boolean(rule.shadow),
            ...(Object.keys(extraMatch).length > 0 ? { extraMatch } : {}),
          };
        })
    : [];

  const combos = Array.isArray(rawPolicy.combos)
    ? rawPolicy.combos
        .filter((combo) => isRecord(combo))
        .map((combo, index) => {
          const seq = Array.isArray(combo.sequence) ? combo.sequence : [];
          return {
            id:
              typeof combo.id === "string" && combo.id
                ? combo.id
                : `combo-${index + 1}`,
            first: typeof seq[0] === "string" ? seq[0] : "",
            second: typeof seq[1] === "string" ? seq[1] : "",
            within: "run",
            action: pickEnum(combo.action, COMBO_ACTIONS, "deny"),
          };
        })
    : [];

  const defaultToolShape = isRecord(rawPerTool["*"]) ? rawPerTool["*"] : {};
  const defaultBudgetBytes =
    Number.isInteger(defaultToolShape.budget_bytes) &&
    defaultToolShape.budget_bytes >= 1
      ? String(defaultToolShape.budget_bytes)
      : "";
  const defaultProject = asPointerArray(defaultToolShape.project);

  const shapingOverrides = Object.entries(rawPerTool)
    .filter(([tool, entry]) => tool !== "*" && isRecord(entry))
    .map(([tool, entry]) => ({
      tool,
      budgetBytes:
        Number.isInteger(entry.budget_bytes) && entry.budget_bytes >= 1
          ? String(entry.budget_bytes)
          : "",
      project: asPointerArray(entry.project),
    }));

  return {
    scanning: {
      configured: hasStoredScanning,
      descriptions,
      shadow,
      argumentsTokens: argTokens,
      resultsTokens: resTokens,
    },
    policy: {
      defaultTierEnabled: hasStoredDefaultTier,
      defaultTier: {
        read_only: pickEnum(
          rawTier.read_only,
          POLICY_ACTIONS,
          DEFAULT_TIER_DEFAULTS.read_only,
        ),
        undeclared: pickEnum(
          rawTier.undeclared,
          POLICY_ACTIONS,
          DEFAULT_TIER_DEFAULTS.undeclared,
        ),
        destructive: pickEnum(
          rawTier.destructive,
          POLICY_ACTIONS,
          DEFAULT_TIER_DEFAULTS.destructive,
        ),
        destructive_prod: pickEnum(
          rawTier.destructive_prod,
          POLICY_ACTIONS,
          DEFAULT_TIER_DEFAULTS.destructive_prod,
        ),
      },
      rules,
      combos,
    },
    flowControl: {
      configured: hasStoredFlow,
      mode: pickEnum(rawFlow.mode, FLOW_MODES, FLOW_CONTROL_DEFAULTS.mode),
      onEgressAfterTaint: pickEnum(
        rawFlow.on_egress_after_taint,
        FLOW_EGRESS_ACTIONS,
        FLOW_CONTROL_DEFAULTS.on_egress_after_taint,
      ),
    },
    shaping: {
      defaultBudgetBytes,
      defaultProject,
      overrides: shapingOverrides,
    },
  };
}

export function serializeScanning(scanning) {
  return {
    descriptions: pickEnum(
      scanning.descriptions,
      SCAN_DESCRIPTION_MODES,
      SCANNING_DEFAULTS.descriptions,
    ),
    arguments: [...(scanning.argumentsTokens || [])],
    results: [...(scanning.resultsTokens || [])],
    shadow: Boolean(scanning.shadow),
  };
}

// P1-1: When defaultTierEnabled is true, ALWAYS emit all four explicit tier
// values so policy/engine.go (cfg.DefaultTier != nil) enforces them. NEVER emit
// default_tier: null unless the admin explicitly switched default tiers OFF
// when it was previously stored.
export function serializePolicy(policy, storedPolicy = null) {
  const rules = (policy.rules || []).map((rule) => {
    const match = {
      tools: asStringArray(rule.tools).map((t) => t.trim()),
      ...(rule.servers?.length ? { servers: rule.servers } : {}),
      ...(rule.extraMatch?.agents?.length
        ? { agents: rule.extraMatch.agents }
        : {}),
      ...(rule.extraMatch?.steps?.length
        ? { steps: rule.extraMatch.steps }
        : {}),
      ...(rule.env?.length ? { env: rule.env } : {}),
    };
    const trimmedWhen = (rule.when || "").trim();
    return {
      id: (rule.id || "").trim(),
      match,
      ...(trimmedWhen ? { when: trimmedWhen } : {}),
      action: pickEnum(rule.action, POLICY_ACTIONS, "approve"),
      reason: (rule.reason || "").trim(),
      ...(rule.shadow ? { shadow: true } : {}),
    };
  });

  const combos = (policy.combos || []).map((combo) => ({
    id: (combo.id || "").trim(),
    sequence: [(combo.first || "").trim(), (combo.second || "").trim()],
    within: "run",
    action: pickEnum(combo.action, COMBO_ACTIONS, "deny"),
  }));

  const storedHadDefaultTier = isRecord(storedPolicy?.default_tier);
  let defaultTierEntry;
  if (policy.defaultTierEnabled) {
    defaultTierEntry = {
      read_only: pickEnum(
        policy.defaultTier?.read_only,
        POLICY_ACTIONS,
        DEFAULT_TIER_DEFAULTS.read_only,
      ),
      undeclared: pickEnum(
        policy.defaultTier?.undeclared,
        POLICY_ACTIONS,
        DEFAULT_TIER_DEFAULTS.undeclared,
      ),
      destructive: pickEnum(
        policy.defaultTier?.destructive,
        POLICY_ACTIONS,
        DEFAULT_TIER_DEFAULTS.destructive,
      ),
      destructive_prod: pickEnum(
        policy.defaultTier?.destructive_prod,
        POLICY_ACTIONS,
        DEFAULT_TIER_DEFAULTS.destructive_prod,
      ),
    };
  } else if (storedHadDefaultTier) {
    defaultTierEntry = null;
  }

  return {
    ...(defaultTierEntry !== undefined
      ? { default_tier: defaultTierEntry }
      : {}),
    rules,
    combos,
  };
}

export function serializeFlowControl(flowControl) {
  return {
    mode: pickEnum(flowControl.mode, FLOW_MODES, FLOW_CONTROL_DEFAULTS.mode),
    on_egress_after_taint: pickEnum(
      flowControl.onEgressAfterTaint,
      FLOW_EGRESS_ACTIONS,
      FLOW_CONTROL_DEFAULTS.on_egress_after_taint,
    ),
  };
}

function parsePositiveInt(value) {
  const trimmed = String(value ?? "").trim();
  if (!trimmed) return null;
  if (!/^\d+$/.test(trimmed)) return NaN;
  const parsed = Number.parseInt(trimmed, 10);
  return parsed >= 1 ? parsed : NaN;
}

export function serializeShapingMap(shaping) {
  const perTool = {};
  const defaultBudget = parsePositiveInt(shaping.defaultBudgetBytes);
  const defaultPointers = asPointerArray(shaping.defaultProject);
  if (Number.isInteger(defaultBudget) || defaultPointers.length > 0) {
    perTool["*"] = {
      ...(Number.isInteger(defaultBudget) ? { budget_bytes: defaultBudget } : {}),
      ...(defaultPointers.length > 0 ? { project: defaultPointers } : {}),
    };
  }

  for (const override of shaping.overrides || []) {
    const tool = (override.tool || "").trim();
    if (!tool) continue;
    const budget = parsePositiveInt(override.budgetBytes);
    const pointers = asPointerArray(override.project);
    if (!Number.isInteger(budget) && pointers.length === 0) continue;
    perTool[tool] = {
      ...(Number.isInteger(budget) ? { budget_bytes: budget } : {}),
      ...(pointers.length > 0 ? { project: pointers } : {}),
    };
  }

  return perTool;
}

function buildShapingPatch(nextShaping, storedShaping) {
  const nextPerTool = serializeShapingMap(nextShaping);
  const storedPerTool = isRecord(storedShaping?.per_tool)
    ? storedShaping.per_tool
    : {};

  if (Object.keys(nextPerTool).length === 0) {
    return Object.keys(storedPerTool).length > 0 ? null : undefined;
  }

  const perToolPatch = {};
  for (const [tool, entry] of Object.entries(nextPerTool)) {
    const prev = isRecord(storedPerTool[tool]) ? storedPerTool[tool] : {};
    const mergedEntry = { ...entry };
    if (prev.budget_bytes !== undefined && entry.budget_bytes === undefined) {
      mergedEntry.budget_bytes = null;
    }
    if (prev.project !== undefined && entry.project === undefined) {
      mergedEntry.project = null;
    }
    perToolPatch[tool] = mergedEntry;
  }

  for (const oldTool of Object.keys(storedPerTool)) {
    if (!Object.hasOwn(nextPerTool, oldTool)) {
      perToolPatch[oldTool] = null;
    }
  }

  return { per_tool: perToolPatch };
}

export function buildGuardrailsPayload(guardrailsForm) {
  return {
    enabled: Boolean(guardrailsForm.enabled),
    blocked_tools: guardrailsForm.blockedTools,
    allowed_servers: guardrailsForm.allowedServers,
    validate_inputs: Boolean(guardrailsForm.validateInputs),
    validate_outputs: Boolean(guardrailsForm.validateOutputs),
    tool_rate_limits: guardrailsForm.toolRateLimits,
  };
}

// RFC 7386 merge-patch payload for mcp.guardrails inside an atomic update-config
// call: emits null tombstones for removed tool_rate_limits keys and any legacy
// non-contract keys (for example custom_patterns) so strict validation passes.
export function buildGuardrailsMergePatch(guardrailsForm, storedGuardrails) {
  const next = buildGuardrailsPayload(guardrailsForm);
  const stored = isRecord(storedGuardrails) ? storedGuardrails : {};
  const storedRates = isRecord(stored.tool_rate_limits)
    ? stored.tool_rate_limits
    : {};

  const rateLimitsPatch = { ...next.tool_rate_limits };
  for (const oldTool of Object.keys(storedRates)) {
    if (!Object.hasOwn(next.tool_rate_limits, oldTool)) {
      rateLimitsPatch[oldTool] = null;
    }
  }

  const legacyDeletes = {};
  for (const key of Object.keys(stored)) {
    if (!GUARDRAIL_ALLOWED_KEYS.has(key)) {
      legacyDeletes[key] = null;
    }
  }

  return {
    ...legacyDeletes,
    ...next,
    tool_rate_limits: rateLimitsPatch,
  };
}

export function hasGuardrailsChanged(guardrailsForm, storedMcpConfig) {
  const baseline = parseGuardrailsForm(storedMcpConfig);
  return (
    JSON.stringify(buildGuardrailsPayload(guardrailsForm)) !==
    JSON.stringify(buildGuardrailsPayload(baseline))
  );
}

export function buildFirewallPatch(firewallForm, storedMcpConfig) {
  const baseline = parseFirewallV2Form(storedMcpConfig);
  const patch = {};

  const nextScanning = serializeScanning(firewallForm.scanning);
  const prevScanning = serializeScanning(baseline.scanning);
  const scanningValuesChanged =
    JSON.stringify(nextScanning) !== JSON.stringify(prevScanning);
  if (
    firewallForm.scanning.configured !== baseline.scanning.configured ||
    scanningValuesChanged
  ) {
    if (firewallForm.scanning.configured || scanningValuesChanged) {
      patch.scanning = nextScanning;
    }
  }

  const nextPolicyComparable = {
    defaultTierEnabled: Boolean(firewallForm.policy.defaultTierEnabled),
    default_tier: firewallForm.policy.defaultTierEnabled
      ? firewallForm.policy.defaultTier
      : null,
    rules: serializePolicy(firewallForm.policy, storedMcpConfig?.policy).rules,
    combos: serializePolicy(firewallForm.policy, storedMcpConfig?.policy)
      .combos,
  };
  const prevPolicyComparable = {
    defaultTierEnabled: Boolean(baseline.policy.defaultTierEnabled),
    default_tier: baseline.policy.defaultTierEnabled
      ? baseline.policy.defaultTier
      : null,
    rules: serializePolicy(baseline.policy, storedMcpConfig?.policy).rules,
    combos: serializePolicy(baseline.policy, storedMcpConfig?.policy).combos,
  };
  if (
    JSON.stringify(nextPolicyComparable) !==
    JSON.stringify(prevPolicyComparable)
  ) {
    patch.policy = serializePolicy(
      firewallForm.policy,
      storedMcpConfig?.policy,
    );
  }

  const nextFlow = serializeFlowControl(firewallForm.flowControl);
  const prevFlow = serializeFlowControl(baseline.flowControl);
  const flowValuesChanged =
    JSON.stringify(nextFlow) !== JSON.stringify(prevFlow);
  if (
    firewallForm.flowControl.configured !== baseline.flowControl.configured ||
    flowValuesChanged
  ) {
    if (firewallForm.flowControl.configured || flowValuesChanged) {
      patch.flow_control = nextFlow;
    }
  }

  const nextShapingMap = serializeShapingMap(firewallForm.shaping);
  const prevShapingMap = serializeShapingMap(baseline.shaping);
  if (JSON.stringify(nextShapingMap) !== JSON.stringify(prevShapingMap)) {
    const shapingPatch = buildShapingPatch(
      firewallForm.shaping,
      storedMcpConfig?.shaping,
    );
    if (shapingPatch !== undefined) {
      patch.shaping = shapingPatch;
    }
  }

  return patch;
}

// RFC 7386 JSON Merge Patch for advancing local baselines immediately on save
// success even if react-query refetches before caller onSuccess runs.
export function applyMcpMergePatch(target, patch) {
  if (!isRecord(patch)) return patch;
  const next = isRecord(target) ? { ...target } : {};
  for (const [key, value] of Object.entries(patch)) {
    if (value === null) {
      delete next[key];
    } else if (isRecord(value)) {
      next[key] = applyMcpMergePatch(next[key], value);
    } else {
      next[key] = value;
    }
  }
  return next;
}

export function hasFirewallV2Changed(firewallForm, storedMcpConfig) {
  return Object.keys(buildFirewallPatch(firewallForm, storedMcpConfig)).length > 0;
}

// --- Validation helpers ---

export function validateBudgetBytes(
  value,
  maxBytes = MAX_BUDGET_BYTES_DEFAULT,
) {
  const trimmed = String(value ?? "").trim();
  if (!trimmed) return "";
  if (!/^\d+$/.test(trimmed)) {
    return "Budget must be a whole number of bytes (at least 1).";
  }
  const num = Number.parseInt(trimmed, 10);
  if (num < 1) {
    return "Budget must be at least 1 byte.";
  }
  if (num > maxBytes) {
    return `Budget must not exceed ${maxBytes.toLocaleString()} bytes (${formatBytesLabel(maxBytes)}).`;
  }
  return "";
}

// Strict RFC 6901 JSON Pointer validation (P2-4): "" is the valid root pointer;
// non-empty pointers must start with "/" and only use ~0 or ~1 escapes.
export function validateJsonPointer(pointer) {
  if (typeof pointer !== "string") {
    return "JSON pointer must be a string.";
  }
  if (pointer === "") return "";
  if (!pointer.startsWith("/")) {
    return `JSON pointer "${pointer}" must be empty ("") or start with "/".`;
  }
  for (let i = 0; i < pointer.length; i += 1) {
    if (pointer[i] === "~") {
      const next = pointer[i + 1];
      if (next !== "0" && next !== "1") {
        return `JSON pointer "${pointer}" has an invalid "~" escape (use ~0 for "~" or ~1 for "/").`;
      }
      i += 1;
    }
  }
  return "";
}

export function validateJsonPointers(rawList) {
  for (const pointer of rawList || []) {
    const err = validateJsonPointer(pointer);
    if (err) return err;
  }
  return "";
}

// Validates a named org guardrail check attached to mcp.scanning.* (P1-2/P1-5).
// Rejects raw URLs, credentials, query strings, spaces, and built-in prefixes.
export function validateOrgCheckName(rawName) {
  const name = String(rawName ?? "").trim();
  if (!name) return "Enter or select a guardrail check name.";
  if (
    hasControlChars(name) ||
    name.includes("://") ||
    name.includes("@") ||
    name.includes("?") ||
    /\s/.test(name)
  ) {
    return "Enter an organization guardrail check name (not a URL or credential). Configure webhook URLs in Organization Guardrails.";
  }
  if (isReservedScannerName(name)) {
    return `"${name}" is a built-in scanner — configure it in the scanning shields above.`;
  }
  if (!ORG_CHECK_NAME_RE.test(name)) {
    return "Check name must be 1–64 characters using letters, numbers, '.', '_', or '-'.";
  }
  return "";
}

// P1-2: refuses attaching any check name not configured in the organization's
// normalized guardrails, preventing fail-closed total MCP outage on typos.
export function validateAttachableOrgCheck(rawName, orgChecks) {
  const syntaxErr = validateOrgCheckName(rawName);
  if (syntaxErr) return syntaxErr;
  const name = String(rawName || "").trim();
  const exists = (orgChecks || []).some((c) => c.name === name);
  if (!exists) {
    return `Check "${name}" was not found in this organization's Guardrails. Create the webhook or custom guardrail in Gateway Guardrails first.`;
  }
  return "";
}

// --- Policy `when` expression validator mirroring internal/mcp/policy/expr.go (P2-3, P2-E) ---

function isUnicodeIdentStart(ch) {
  return ch === "_" || UNICODE_LETTER_RE.test(ch);
}

function isUnicodeIdentPart(ch) {
  return (
    ch === "_" || UNICODE_LETTER_RE.test(ch) || UNICODE_DIGIT_RE.test(ch)
  );
}

function tokenizeWhenExpr(src) {
  const chars = Array.from(src);
  const tokens = [];
  const n = chars.length;
  let i = 0;

  const push = (kind, val) => {
    if (tokens.length >= MAX_EXPR_TOKENS) {
      throw new Error(
        `Expression is too complex (maximum ${MAX_EXPR_TOKENS} tokens).`,
      );
    }
    tokens.push({ kind, val });
  };

  while (i < n) {
    const ch = chars[i];
    if (ch === " " || ch === "\t" || ch === "\n" || ch === "\r") {
      i += 1;
      continue;
    }
    if (ch === "(") {
      push("lparen", "(");
      i += 1;
      continue;
    }
    if (ch === ")") {
      push("rparen", ")");
      i += 1;
      continue;
    }
    if (ch === "[") {
      push("lbracket", "[");
      i += 1;
      continue;
    }
    if (ch === "]") {
      push("rbracket", "]");
      i += 1;
      continue;
    }
    if (ch === ".") {
      push("dot", ".");
      i += 1;
      continue;
    }
    if (ch === ",") {
      push("comma", ",");
      i += 1;
      continue;
    }
    if (ch === "!") {
      if (i + 1 < n && chars[i + 1] === "=") {
        push("neq", "!=");
        i += 2;
      } else {
        push("not", "!");
        i += 1;
      }
      continue;
    }
    if (ch === "=") {
      if (i + 1 < n && chars[i + 1] === "=") {
        push("eq", "==");
        i += 2;
        continue;
      }
      throw new Error('Expected "==" (single "=" is not valid).');
    }
    if (ch === "&") {
      if (i + 1 < n && chars[i + 1] === "&") {
        push("and", "&&");
        i += 2;
        continue;
      }
      throw new Error('Expected "&&" (single "&" is not valid).');
    }
    if (ch === "|") {
      if (i + 1 < n && chars[i + 1] === "|") {
        push("or", "||");
        i += 2;
        continue;
      }
      throw new Error('Expected "||" (single "|" is not valid).');
    }
    if (ch === "<") {
      if (i + 1 < n && chars[i + 1] === "=") {
        push("lte", "<=");
        i += 2;
      } else {
        push("lt", "<");
        i += 1;
      }
      continue;
    }
    if (ch === ">") {
      if (i + 1 < n && chars[i + 1] === "=") {
        push("gte", ">=");
        i += 2;
      } else {
        push("gt", ">");
        i += 1;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      const quote = ch;
      i += 1;
      let closed = false;
      while (i < n) {
        const c = chars[i];
        if (c === "\\") {
          if (i + 1 >= n) throw new Error("Unterminated escape in string.");
          i += 2;
          continue;
        }
        if (c === quote) {
          closed = true;
          i += 1;
          break;
        }
        i += 1;
      }
      if (!closed) throw new Error("Unterminated string literal.");
      push("string", quote);
      continue;
    }
    if (
      (ch >= "0" && ch <= "9") ||
      (ch === "-" && i + 1 < n && chars[i + 1] >= "0" && chars[i + 1] <= "9")
    ) {
      const start = i;
      if (ch === "-") i += 1;
      let seenDot = false;
      while (i < n) {
        const c = chars[i];
        if (c >= "0" && c <= "9") {
          i += 1;
        } else if (c === "." && !seenDot) {
          seenDot = true;
          i += 1;
        } else {
          break;
        }
      }
      const numStr = chars.slice(start, i).join("");
      if (!Number.isFinite(Number(numStr))) {
        throw new Error(`Invalid number "${numStr}".`);
      }
      push("number", numStr);
      continue;
    }
    if (isUnicodeIdentStart(ch)) {
      const start = i;
      while (i < n && isUnicodeIdentPart(chars[i])) i += 1;
      const word = chars.slice(start, i).join("");
      if (word === "true" || word === "false") push("bool", word);
      else if (word === "null") push("null", word);
      else if (word === "and") push("and", word);
      else if (word === "or") push("or", word);
      else if (word === "not") push("not", word);
      else push("ident", word);
      continue;
    }
    throw new Error(`Unexpected character "${ch}".`);
  }

  tokens.push({ kind: "eof", val: "" });
  return tokens;
}

export function validatePolicyWhenExpr(raw) {
  if (typeof raw !== "string") return "";
  // P2-E: enforce UTF-8 byte length matching Go len(src) > 4096.
  if (UTF8_ENCODER.encode(raw).length > MAX_EXPR_BYTES) {
    return `Condition exceeds maximum length (${MAX_EXPR_BYTES} bytes).`;
  }
  const trimmed = raw.trim();
  if (!trimmed) return "";

  try {
    const tokens = tokenizeWhenExpr(trimmed);
    let pos = 0;
    const cur = () => tokens[pos] || { kind: "eof", val: "" };
    const advance = () => {
      const t = cur();
      if (pos < tokens.length) pos += 1;
      return t;
    };

    const parseOr = (depth) => {
      if (depth > MAX_EXPR_AST_DEPTH) {
        throw new Error("Expression exceeds maximum nesting depth.");
      }
      parseAnd(depth + 1);
      while (cur().kind === "or") {
        advance();
        parseAnd(depth + 1);
      }
    };

    const parseAnd = (depth) => {
      if (depth > MAX_EXPR_AST_DEPTH) {
        throw new Error("Expression exceeds maximum nesting depth.");
      }
      parseNot(depth + 1);
      while (cur().kind === "and") {
        advance();
        parseNot(depth + 1);
      }
    };

    const parseNot = (depth) => {
      if (depth > MAX_EXPR_AST_DEPTH) {
        throw new Error("Expression exceeds maximum nesting depth.");
      }
      if (cur().kind === "not") {
        advance();
        parseNot(depth + 1);
        return;
      }
      parseCmp(depth + 1);
    };

    const parseCmp = (depth) => {
      if (depth > MAX_EXPR_AST_DEPTH) {
        throw new Error("Expression exceeds maximum nesting depth.");
      }
      parsePrimary(depth + 1);
      const t = cur();
      if (
        t.kind === "eq" ||
        t.kind === "neq" ||
        t.kind === "lt" ||
        t.kind === "lte" ||
        t.kind === "gt" ||
        t.kind === "gte"
      ) {
        advance();
        parsePrimary(depth + 1);
      } else if (t.kind === "ident" && INFIX_CMP_IDENTS.has(t.val)) {
        advance();
        parsePrimary(depth + 1);
      }
    };

    const parseArgList = (depth) => {
      if (cur().kind !== "lparen") throw new Error('Expected "(".');
      advance();
      let count = 0;
      while (cur().kind !== "rparen" && cur().kind !== "eof") {
        parseOr(depth + 1);
        count += 1;
        if (cur().kind === "comma") {
          advance();
          continue;
        }
        break;
      }
      if (cur().kind !== "rparen") throw new Error('Expected ")".');
      advance();
      return count;
    };

    const parsePostfix = (depth) => {
      if (depth > MAX_EXPR_AST_DEPTH) {
        throw new Error("Expression exceeds maximum nesting depth.");
      }
      while (cur().kind === "dot" || cur().kind === "lbracket") {
        if (cur().kind === "dot") {
          advance();
          if (cur().kind !== "ident") {
            throw new Error('Expected identifier after ".". ');
          }
          const field = advance().val;
          if (cur().kind === "lparen") {
            const argCount = parseArgList(depth + 1);
            if (EXPR_METHODS_1_ARG.has(field)) {
              if (argCount !== 1) {
                throw new Error(`${field}() requires 1 argument.`);
              }
            } else if (EXPR_METHODS_0_ARGS.has(field)) {
              if (argCount !== 0) {
                throw new Error(`${field}() takes no arguments.`);
              }
            } else {
              throw new Error(`Unsupported method "${field}".`);
            }
          }
        } else {
          advance();
          parseOr(depth + 1);
          if (cur().kind !== "rbracket") throw new Error('Expected "]".');
          advance();
        }
      }
    };

    const parsePrimary = (depth) => {
      if (depth > MAX_EXPR_AST_DEPTH) {
        throw new Error("Expression exceeds maximum nesting depth.");
      }
      const t = cur();
      if (t.kind === "lparen") {
        advance();
        parseOr(depth + 1);
        if (cur().kind !== "rparen") throw new Error('Expected ")".');
        advance();
        parsePostfix(depth + 1);
        return;
      }
      if (t.kind === "lbracket") {
        advance();
        while (cur().kind !== "rbracket" && cur().kind !== "eof") {
          parseOr(depth + 1);
          if (cur().kind === "comma") {
            advance();
            continue;
          }
          break;
        }
        if (cur().kind !== "rbracket") throw new Error('Expected "]".');
        advance();
        parsePostfix(depth + 1);
        return;
      }
      if (
        t.kind === "string" ||
        t.kind === "number" ||
        t.kind === "bool" ||
        t.kind === "null"
      ) {
        advance();
        parsePostfix(depth + 1);
        return;
      }
      if (t.kind === "ident") {
        advance();
        if (cur().kind === "lparen") {
          const argCount = parseArgList(depth + 1);
          if (t.val !== "len") {
            throw new Error(`Unsupported function "${t.val}".`);
          }
          if (argCount !== 1) {
            throw new Error("len() requires 1 argument.");
          }
        }
        parsePostfix(depth + 1);
        return;
      }
      throw new Error(
        t.kind === "eof"
          ? "Unexpected end of expression."
          : `Unexpected token "${t.val}".`,
      );
    };

    parseOr(0);
    if (cur().kind !== "eof") {
      throw new Error(`Unexpected token "${cur().val}".`);
    }
    return "";
  } catch (err) {
    return `Invalid condition: ${err.message.trim()}`;
  }
}

export function validatePolicyRuleDraft(draft, existingIds = []) {
  const id = (draft.id || "").trim();
  if (!id) return "Rule ID is required.";
  if (existingIds.includes(id)) {
    return `A rule with ID "${id}" already exists.`;
  }
  const tools = asStringArray(draft.tools).map((t) => t.trim());
  if (tools.length === 0) {
    return "Add at least one tool glob (for example, gmail__send_*).";
  }
  if (!POLICY_ACTIONS.includes(draft.action)) {
    return "Select allow, approve, or deny.";
  }
  const whenErr = validatePolicyWhenExpr(draft.when || "");
  if (whenErr) return whenErr;
  return "";
}

export function validatePolicyComboDraft(draft, existingIds = []) {
  const id = (draft.id || "").trim();
  if (!id) return "Sequence ID is required.";
  if (existingIds.includes(id)) {
    return `A sequence rule with ID "${id}" already exists.`;
  }
  if (!(draft.first || "").trim() || !(draft.second || "").trim()) {
    return "Enter both the first and second tool patterns.";
  }
  if (!COMBO_ACTIONS.includes(draft.action)) {
    return "Select deny or approve.";
  }
  return "";
}

export function formatBytesLabel(value) {
  const num = parsePositiveInt(value);
  if (!Number.isInteger(num)) return "";
  if (num < 1024) return `${num} B`;
  if (num < 1024 * 1024) {
    return `${(num / 1024).toFixed(num % 1024 === 0 ? 0 : 1)} KB`;
  }
  return `${(num / (1024 * 1024)).toFixed(1)} MB`;
}
