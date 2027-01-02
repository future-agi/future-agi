// Pure schema parsing, validation, and RFC 7386 merge-patch builders aligned 1:1
// with agentcc-gateway/internal/tenant/config_mcp.go and
// api_contracts/gateway/agentcc-admin.schema.json (MCPOrgConfig).

export const SCAN_DESCRIPTION_MODES = ["off", "warn", "block"];
export const PROMPT_INJECTION_MODES = ["off", "warn", "block"];
export const PII_ACTIONS = ["block", "redact", "mask", "hash"];
export const SECRET_ACTIONS = ["redact", "block"];
export const POLICY_ACTIONS = ["allow", "approve", "deny"];
export const COMBO_ACTIONS = ["deny", "approve"];
export const POLICY_ENVS = ["prod", "staging", "dev"];
export const FLOW_MODES = ["off", "shadow", "enforce"];
export const FLOW_EGRESS_ACTIONS = ["approve", "deny"];
export const WEBHOOK_STAGES = ["pre", "post", "both"];
export const WEBHOOK_MODES = ["override", "block", "continue"];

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

const PII_NAMES = new Set(["pii-detection", "pii", "pii-detector"]);
const SECRET_NAMES = new Set(["secret-detection", "secrets", "secret"]);
const INJECTION_NAMES = new Set([
  "prompt-injection",
  "injection",
  "prompt_injection",
]);

const JSON_POINTER_RE = /^(\/.*)?$/;
function hasControlChars(text) {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

function isRecord(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function asStringArray(value) {
  if (!Array.isArray(value)) return [];
  return value.filter((item) => typeof item === "string" && item.trim() !== "");
}

function pickEnum(value, allowed, fallback) {
  return typeof value === "string" && allowed.includes(value)
    ? value
    : fallback;
}

function parseWebhookToken(token) {
  if (typeof token !== "string" || !token.startsWith("webhook:")) return null;
  const rest = token.slice("webhook:".length);
  for (const mode of WEBHOOK_MODES) {
    const prefix = `${mode}:`;
    if (rest.startsWith(prefix)) {
      const url = rest.slice(prefix.length).trim();
      return url ? { mode, url } : null;
    }
  }
  const url = rest.trim();
  if (url.startsWith("http://") || url.startsWith("https://")) {
    return { mode: "override", url };
  }
  return null;
}

function parseScannerList(entries) {
  let hasInjection = false;
  let injectionMode = null;
  let hasPii = false;
  let piiAction = null;
  let hasSecrets = false;
  let secretAction = null;
  const webhooks = [];
  const extras = [];

  for (const raw of asStringArray(entries)) {
    const token = raw.trim();
    const webhook = parseWebhookToken(token);
    if (webhook) {
      webhooks.push(webhook);
      continue;
    }

    const colonIdx = token.indexOf(":");
    const base = (colonIdx === -1 ? token : token.slice(0, colonIdx)).toLowerCase();
    const param = colonIdx === -1 ? "" : token.slice(colonIdx + 1).toLowerCase();

    if (INJECTION_NAMES.has(base)) {
      hasInjection = true;
      if (param === "warn" || param === "block") {
        injectionMode = param;
      } else if (!injectionMode) {
        injectionMode = "block";
      }
      continue;
    }

    if (PII_NAMES.has(base)) {
      hasPii = true;
      if (PII_ACTIONS.includes(param)) {
        piiAction = param;
      } else if (!piiAction) {
        piiAction = "block";
      }
      continue;
    }

    if (SECRET_NAMES.has(base)) {
      hasSecrets = true;
      if (SECRET_ACTIONS.includes(param)) {
        secretAction = param;
      } else if (!secretAction) {
        secretAction = "redact";
      }
      continue;
    }

    extras.push(token);
  }

  return {
    hasInjection,
    injectionMode,
    hasPii,
    piiAction,
    hasSecrets,
    secretAction,
    webhooks,
    extras,
  };
}

function mergeWebhooks(preHooks, postHooks) {
  const byKey = new Map();
  const upsert = (hook, stage) => {
    const key = `${hook.mode}::${hook.url}`;
    const existing = byKey.get(key);
    if (!existing) {
      byKey.set(key, {
        id: key,
        url: hook.url,
        mode: hook.mode,
        stage,
      });
    } else if (existing.stage !== stage) {
      existing.stage = "both";
    }
  };
  preHooks.forEach((h) => upsert(h, "pre"));
  postHooks.forEach((h) => upsert(h, "post"));
  return Array.from(byKey.values());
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
  const rawScanning = isRecord(mcp.scanning) ? mcp.scanning : {};
  const rawPolicy = isRecord(mcp.policy) ? mcp.policy : {};
  const rawTier = isRecord(rawPolicy.default_tier) ? rawPolicy.default_tier : {};
  const rawFlow = isRecord(mcp.flow_control) ? mcp.flow_control : {};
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

  const argParsed = parseScannerList(rawScanning.arguments);
  const resParsed = parseScannerList(rawScanning.results);

  const injectionActive = argParsed.hasInjection || resParsed.hasInjection;
  let promptInjectionMode = descriptions;
  if (argParsed.injectionMode === "block" || resParsed.injectionMode === "block") {
    promptInjectionMode = "block";
  } else if (
    argParsed.injectionMode === "warn" ||
    resParsed.injectionMode === "warn"
  ) {
    promptInjectionMode = "warn";
  } else if (!injectionActive && descriptions === "off") {
    promptInjectionMode = "off";
  }

  const piiEnabled = argParsed.hasPii || resParsed.hasPii;
  const piiAction =
    resParsed.piiAction || argParsed.piiAction || "redact";

  const secretsEnabled = argParsed.hasSecrets || resParsed.hasSecrets;
  const secretAction =
    resParsed.secretAction || argParsed.secretAction || "redact";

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
            id: typeof rule.id === "string" && rule.id ? rule.id : `rule-${index + 1}`,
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
  const defaultProject = asStringArray(defaultToolShape.project);

  const shapingOverrides = Object.entries(rawPerTool)
    .filter(([tool, entry]) => tool !== "*" && isRecord(entry))
    .map(([tool, entry]) => ({
      tool,
      budgetBytes:
        Number.isInteger(entry.budget_bytes) && entry.budget_bytes >= 1
          ? String(entry.budget_bytes)
          : "",
      project: asStringArray(entry.project),
    }));

  return {
    scanning: {
      descriptions,
      shadow,
      promptInjectionMode,
      scanArguments: argParsed.hasInjection,
      scanResults: resParsed.hasInjection,
      pii: {
        enabled: piiEnabled,
        action: piiAction,
        arguments: piiEnabled ? argParsed.hasPii : true,
        results: piiEnabled ? resParsed.hasPii : true,
      },
      secrets: {
        enabled: secretsEnabled,
        action: secretAction,
        arguments: secretsEnabled ? argParsed.hasSecrets : true,
        results: secretsEnabled ? resParsed.hasSecrets : true,
      },
      webhooks: mergeWebhooks(argParsed.webhooks, resParsed.webhooks),
      extraArguments: argParsed.extras,
      extraResults: resParsed.extras,
    },
    policy: {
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
  const args = [];
  const results = [];

  if (scanning.promptInjectionMode !== "off") {
    const token =
      scanning.promptInjectionMode === "warn"
        ? "prompt-injection:warn"
        : "prompt-injection";
    if (scanning.scanArguments) args.push(token);
    if (scanning.scanResults) results.push(token);
  }

  if (scanning.pii.enabled) {
    const action = pickEnum(scanning.pii.action, PII_ACTIONS, "redact");
    const token = `pii-detection:${action}`;
    if (scanning.pii.arguments) args.push(token);
    if (scanning.pii.results) results.push(token);
  }

  if (scanning.secrets.enabled) {
    const action = pickEnum(scanning.secrets.action, SECRET_ACTIONS, "redact");
    const token = `secret-detection:${action}`;
    if (scanning.secrets.arguments) args.push(token);
    if (scanning.secrets.results) results.push(token);
  }

  for (const hook of scanning.webhooks || []) {
    const url = (hook.url || "").trim();
    if (!url) continue;
    const mode = pickEnum(hook.mode, WEBHOOK_MODES, "override");
    const token = `webhook:${mode}:${url}`;
    if (hook.stage === "pre" || hook.stage === "both") args.push(token);
    if (hook.stage === "post" || hook.stage === "both") results.push(token);
  }

  for (const extra of scanning.extraArguments || []) {
    if (!args.includes(extra)) args.push(extra);
  }
  for (const extra of scanning.extraResults || []) {
    if (!results.includes(extra)) results.push(extra);
  }

  return {
    descriptions: pickEnum(
      scanning.descriptions,
      SCAN_DESCRIPTION_MODES,
      SCANNING_DEFAULTS.descriptions,
    ),
    arguments: Array.from(new Set(args)),
    results: Array.from(new Set(results)),
    shadow: Boolean(scanning.shadow),
  };
}

export function serializePolicy(policy) {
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

  return {
    default_tier: {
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
    },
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
  const defaultPointers = asStringArray(shaping.defaultProject).map((p) =>
    p.trim(),
  );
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
    const pointers = asStringArray(override.project).map((p) => p.trim());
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
  if (JSON.stringify(nextScanning) !== JSON.stringify(prevScanning)) {
    patch.scanning = nextScanning;
  }

  const nextPolicy = serializePolicy(firewallForm.policy);
  const prevPolicy = serializePolicy(baseline.policy);
  if (JSON.stringify(nextPolicy) !== JSON.stringify(prevPolicy)) {
    patch.policy = nextPolicy;
  }

  const nextFlow = serializeFlowControl(firewallForm.flowControl);
  const prevFlow = serializeFlowControl(baseline.flowControl);
  if (JSON.stringify(nextFlow) !== JSON.stringify(prevFlow)) {
    patch.flow_control = nextFlow;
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

export function hasFirewallV2Changed(firewallForm, storedMcpConfig) {
  return Object.keys(buildFirewallPatch(firewallForm, storedMcpConfig)).length > 0;
}

// Validation helpers.
export function validateBudgetBytes(value) {
  const trimmed = String(value ?? "").trim();
  if (!trimmed) return "";
  if (!/^\d+$/.test(trimmed)) {
    return "Budget must be a whole number of bytes (at least 1).";
  }
  const num = Number.parseInt(trimmed, 10);
  if (num < 1) {
    return "Budget must be at least 1 byte.";
  }
  return "";
}

export function validateJsonPointers(rawList) {
  for (const pointer of rawList) {
    const trimmed = String(pointer || "").trim();
    if (!trimmed) continue;
    if (!JSON_POINTER_RE.test(trimmed)) {
      return `JSON pointer "${trimmed}" must start with "/".`;
    }
  }
  return "";
}

export function validateWebhookUrl(rawUrl) {
  const trimmed = String(rawUrl || "").trim();
  if (!trimmed) return "Enter a webhook URL.";
  if (hasControlChars(trimmed) || /\s/.test(trimmed)) {
    return "Webhook URL cannot contain spaces or control characters.";
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return "Webhook URL must start with https:// or http://.";
    }
    if (!parsed.hostname) {
      return "Webhook URL must include a hostname.";
    }
    return "";
  } catch {
    return "Enter a valid URL (for example, https://firewall.example.com/hook).";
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
  if (num < 1024 * 1024) return `${(num / 1024).toFixed(num % 1024 === 0 ? 0 : 1)} KB`;
  return `${(num / (1024 * 1024)).toFixed(1)} MB`;
}
