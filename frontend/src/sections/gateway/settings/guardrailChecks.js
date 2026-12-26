// Opt-in validation for effective selected-key policies. The shared org editor
// keeps its existing contract; do not normalize strings used by the matcher.
export const keywordConfigErrors = (config) => {
  const errors = {};
  if (!config || typeof config !== "object" || Array.isArray(config)) {
    return { words: "Enter words as a nonempty array of strings." };
  }
  const nonblank = (value) =>
    Array.isArray(value) &&
    value.every((item) => typeof item === "string" && item.trim());
  // As the gateway reads it: with patterns (Go regular expressions), words
  // may be empty or absent, as long as one word or pattern is given.
  if (!("patterns" in config)) {
    if (!nonblank(config.words) || config.words.length === 0) {
      errors.words =
        "Enter words as a nonempty array of strings, with no blank entries.";
    }
  } else {
    if ("words" in config && !nonblank(config.words)) {
      errors.words =
        "Enter words as an array of strings, with no blank entries.";
    }
    if (!nonblank(config.patterns)) {
      errors.patterns =
        "Enter patterns as an array of Go regular expressions, with no blank entries.";
    } else {
      const patternError = config.patterns
        .map(boundedGoPatternError)
        .find(Boolean);
      if (patternError) {
        errors.patterns = patternError;
      } else if (
        !errors.words &&
        !config.patterns.length &&
        !config.words?.length
      ) {
        errors.patterns = "Enter at least one word or pattern.";
      }
    }
  }
  if ("whole_word" in config && typeof config.whole_word !== "boolean") {
    errors.whole_word = "Whole word must be a boolean.";
  }
  if (
    "max_matches" in config &&
    (!Number.isInteger(config.max_matches) ||
      config.max_matches <= 0 ||
      config.max_matches >= 2 ** 63)
  ) {
    errors.max_matches = "Max matches must be a positive integer below 2^63.";
  }
  return errors;
};

// A line editor cannot losslessly represent malformed types or embedded
// newlines. Show the original JSON for explicit correction instead of coercing
// mixed entries to strings or silently dropping them.
export const keywordConfigNeedsJson = (config) => {
  if (config === undefined) return false;
  if (!config || typeof config !== "object" || Array.isArray(config))
    return true;
  // The line editor edits words only, so patterns are edited as JSON.
  if ("patterns" in config) return true;
  const errors = keywordConfigErrors(config);
  return Boolean(
    errors.whole_word ||
      errors.max_matches ||
      ("words" in config &&
        (!Array.isArray(config.words) ||
          config.words.some(
            (word) => typeof word !== "string" || /[\r\n]/.test(word),
          ))),
  );
};

// These are the concrete Go leaf catalogs, not the broader reference API IDs.
// Keep aligned with internal/guardrails/{pii,contentmod,secrets,indirect} constructors.
const SELECTORS = {
  "pii-detection": {
    field: "entities",
    values: [
      "email",
      "phone",
      "ssn",
      "credit_card",
      "ipv4",
      "ipv6",
      "dob",
      "passport",
      "drivers_license",
      "iban",
      "zip_code",
      "aws_key",
      "api_key",
      "url_credentials",
      "mac_address",
      "ein",
      "mrn",
      "bitcoin",
    ],
  },
  "prompt-injection": {
    field: "categories",
    values: [
      "structured_role_injection",
      "instruction_override",
      "role_manipulation",
      "system_prompt_extraction",
      "delimiter_injection",
      "encoding_bypass",
    ],
  },
  "indirect-prompt-injection": {
    field: "categories",
    values: [
      "instruction_override",
      "role_hijack",
      "delimiter_injection",
      "exfiltration",
      "tool_invocation",
      "system_prompt_extraction",
      "encoding_smuggling",
      "context_manipulation",
      "structured_payload",
      "model_addressing",
    ],
  },
  "content-moderation": {
    field: "categories",
    values: ["toxicity", "hate_speech", "violence", "sexual", "self_harm"],
  },
  "secret-detection": {
    field: "types",
    values: [
      "aws_access_key",
      "aws_secret_key",
      "github_token",
      "gitlab_token",
      "slack_token",
      "stripe_key",
      "openai_key",
      "private_key",
      "connection_string",
      "jwt",
      "password_assign",
    ],
  },
};

const selectorHelp = (name) =>
  `Use a ${SELECTORS[name].field} array with these exact names: ${SELECTORS[name].values.join(", ")}. Omitted or empty selectors use the default detectors.`;

const BUILTIN_CONFIG_HELP = {
  ...Object.fromEntries(
    Object.keys(SELECTORS).map((name) => [name, selectorHelp(name)]),
  ),
  "pii-detection": `${selectorHelp("pii-detection")} With "international_formats": true it also finds phone numbers of all countries that start with + and the country code, and IBANs with spaces.`,
  "language-detection":
    'Use an allowed_scripts array of strings, for example {"allowed_scripts":["latin"]}. Script names are case-insensitive. Empty settings impose no restriction.',
  "topic-restriction":
    'Use allowed_topics or forbidden_topics arrays of objects, each with an optional string name and a nonempty keywords array of strings. Example: {"forbidden_topics":[{"name":"restricted","keywords":["restricted"]}]}. Empty settings impose no restriction.',
  "input-validation":
    "Use deny_patterns and require_patterns arrays of Go regex strings. Length limits (min_message_length, max_message_length, max_total_length) are optional nonnegative integers; zero disables a limit. Common syntax errors, lookarounds and backreferences are rejected here. Character ranges, repetitions and Unicode class names are checked when you save. A saved pattern that the gateway cannot read is named beside its check.",
};

const BUILTIN_ALIASES = {
  "pii-detector": "pii-detection",
  "secrets-detector": "secret-detection",
  "injection-detector": "prompt-injection",
};
export const canonicalCheckName = (name) =>
  Object.hasOwn(BUILTIN_ALIASES, name) ? BUILTIN_ALIASES[name] : name;
export const hasDuplicateCheckIdentity = (checks) => {
  const names = checks.map((check) => canonicalCheckName(check.name));
  return new Set(names).size !== names.length;
};
// The key a checks map stores a catalog check under. A map can use a rule-name
// alias (pii-detector for pii-detection); a key equal to the catalog name wins.
export const storedCheckKey = (checks, name) => {
  if (Object.hasOwn(checks, name)) return name;
  const alias = Object.keys(checks).find(
    (key) => canonicalCheckName(key) === name,
  );
  return alias ?? name;
};

// The actions the gateway runs on every check. It treats any other action,
// including Mask, as Log, so Mask is shown only on a rule that already has it.
export const CHECK_ACTIONS = ["block", "warn", "log"];
// Redact rewrites the matched text and forwards the request. Only checks that
// can rewrite a request offer it; the gateway runs it as Log on any other.
export const REDACT_CHECKS = [
  "pii-detection",
  "secret-detection",
  "keyword-blocklist",
];
export const canRedact = (name) =>
  REDACT_CHECKS.includes(canonicalCheckName(name));
// The actions a check can be given, strongest first.
export const checkActionsFor = (name) =>
  canRedact(name) ? ["block", "redact", "warn", "log"] : CHECK_ACTIONS;
const actionLabel = (action) => action[0].toUpperCase() + action.slice(1);
// "Block, Warn or Log", with Redact for a check that can redact.
export const actionChoicesText = (name) => {
  const labels = checkActionsFor(name).map(actionLabel);
  return `${labels.slice(0, -1).join(", ")} or ${labels.at(-1)}`;
};
export const MASK_ACTION_WARNING =
  "The gateway treats the Mask action as Log. This action does not mask content.";

export const PII_REMEDIATION_OPTIONS = [
  { value: "none", label: "None (detect only)" },
  { value: "mask", label: "Mask (replace with ***)" },
  { value: "redact", label: "Redact (replace with [REDACTED:<type>])" },
  { value: "hash", label: "Hash (replace with [SHA:...])" },
];

export const PII_REMEDIATION_HELPER =
  "Rewrites detected PII on chat routes when action is Warn or Log. Content is not redacted on pass-through routes.";

// The PII check's remediation setting, as the Settings and Rules editors
// offer it.
export const PII_REMEDIATION_FIELD = {
  key: "remediation",
  label: "PII Remediation",
  type: "select",
  defaultValue: "none",
  options: PII_REMEDIATION_OPTIONS,
  helperText: PII_REMEDIATION_HELPER,
};

export function isCloudFutureAgiBaseUrl(rawUrl) {
  const value = String(rawUrl || "").trim();
  if (!value) return false;
  try {
    const parsed = new URL(value);
    const host = parsed.hostname.toLowerCase();
    return host === "futureagi.com" || host.endsWith(".futureagi.com");
  } catch {
    return /^https?:\/\/(?:[\w-]+\.)*futureagi\.com(?:[:/]|$)/i.test(value);
  }
}

export function isSelfHostedOrigin() {
  if (typeof window === "undefined" || !window.location?.hostname) return false;
  const host = window.location.hostname.toLowerCase();
  return host !== "futureagi.com" && !host.endsWith(".futureagi.com");
}

export const hasBuiltinConfigEditor = (name) =>
  Object.hasOwn(BUILTIN_CONFIG_HELP, canonicalCheckName(name));
export const builtinConfigHelp = (name) => {
  const canonical = canonicalCheckName(name);
  const details = {
    "prompt-injection":
      " Sensitivity is high, medium (default) or low, case-insensitive.",
    "indirect-prompt-injection":
      " Sensitivity is high, medium (default) or low, case-insensitive. scan_roles lists which messages to read: tool and function (default), plus system, developer or assistant; user is rejected. max_scan_bytes is the bytes read per message, 1024 to 16777216 (default 262144). on_oversize is scan_ends (default, reads the first and last halves of a longer message) or unavailable (fails the check instead).",
    "content-moderation":
      " category_threshold is a positive integer match count (default 3), not confidence. Weights are finite numbers; zero/negative weights use default 1. The maximum weighted score, boosted by any category scoring at least 0.9, must strictly exceed the confidence threshold.",
  };
  return BUILTIN_CONFIG_HELP[canonical] + (details[canonical] || "");
};
export const isConfigObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const isText = (value) =>
  typeof value === "string" && !/[\uD800-\uDFFF]/u.test(value);
const isStringArray = (value) => Array.isArray(value) && value.every(isText);

// Deliberately bounded syntax checks, NOT JS RegExp compilation or an RE2
// parser. Track classes, escaping and Go quoting so valid Go-only syntax is
// preserved. Ranges, repetition bounds and Unicode class names are left to Go.
const boundedGoPatternError = (pattern) => {
  let depth = 0;
  let inClass = false;
  let classFirst = false;
  for (let i = 0; i < pattern.length; i += 1) {
    const char = pattern[i];
    if (char === "\\") {
      if (i + 1 === pattern.length) return "Pattern has a trailing escape.";
      const escaped = pattern[i + 1];
      if (escaped === "Q" && !inClass) {
        const end = pattern.indexOf("\\E", i + 2);
        if (end < 0) break; // Go permits quoting through the end of the pattern.
        i = end + 1;
        continue;
      }
      if (
        (/[1-9]/.test(escaped) &&
          (/[89]/.test(escaped) || !/[0-7]/.test(pattern[i + 2] || ""))) ||
        (/[kg]/.test(escaped) && /[<{']/.test(pattern[i + 2] || ""))
      ) {
        return "Pattern uses a backreference unsupported by Go.";
      }
      i += 1;
      if (inClass) classFirst = false;
      continue;
    }
    if (inClass) {
      if (pattern.startsWith("[:", i)) {
        const end = pattern.indexOf(":]", i + 2);
        if (end >= 0) {
          i = end + 1;
          classFirst = false;
          continue;
        }
      }
      if (char === "]" && !classFirst) inClass = false;
      classFirst = false;
    } else if (char === "[") {
      inClass = true;
      classFirst = true;
      if (pattern[i + 1] === "^") i += 1;
    } else if (char === "(") {
      if (
        ["(?=", "(?!", "(?<=", "(?<!", "(?P="].some((prefix) =>
          pattern.startsWith(prefix, i),
        )
      ) {
        return "Pattern uses lookaround or a backreference unsupported by Go.";
      }
      depth += 1;
    } else if (char === ")") {
      if (depth === 0) return "Pattern has an unmatched closing group.";
      depth -= 1;
    }
  }
  if (inClass) return "Pattern has an unterminated character class.";
  if (depth) return "Pattern has an unterminated group.";
  return null;
};

// Opt-in only: selected key policies validate effective enabled config. Custom
// names and the shared org editor keep their own contracts. No coercion, mutation
// or raw parameter values in errors. Missing config intentionally uses defaults;
// explicit null/scalars/arrays do not.
const MODERATION_COUNTS = {
  toxicity: 15,
  hate_speech: 15,
  violence: 15,
  sexual: 13,
  self_harm: 15,
};
const moderationErrors = (config, threshold) => {
  const count = Object.hasOwn(config, "category_threshold")
    ? config.category_threshold
    : 3;
  if (!Number.isInteger(count) || count <= 0 || count >= 2 ** 63) {
    return {
      category_threshold:
        "category_threshold must be a positive representable integer below 2^63.",
    };
  }
  const weights = Object.hasOwn(config, "weights") ? config.weights : {};
  if (!isConfigObject(weights))
    return { weights: "Weights must be a JSON object." };
  if (
    Object.keys(MODERATION_COUNTS).some(
      (name) => name in weights && !Number.isFinite(weights[name]),
    )
  ) {
    return { weights: "Known category weights must be finite numbers." };
  }
  const selected = new Set(
    config.categories?.length
      ? config.categories
      : Object.keys(MODERATION_COUNTS),
  );
  let weightedSum = 0;
  let totalWeight = 0;
  let maximum = 0;
  Object.entries(MODERATION_COUNTS).forEach(([name, phrases]) => {
    if (!selected.has(name)) return;
    // Match the constructor: <=0 means default weight1, not disabled.
    const weight = weights[name] > 0 ? weights[name] : 1;
    const score = Math.min(1, phrases / count);
    weightedSum += score * weight;
    totalWeight += weight;
    maximum = Math.max(maximum, score);
  });
  if (!Number.isFinite(totalWeight) || !Number.isFinite(weightedSum)) {
    return { weights: "Category weights must have a finite aggregate." };
  }
  let aggregate = weightedSum / totalWeight;
  if (maximum >= 0.9 && aggregate < maximum) aggregate = maximum;
  if (!(aggregate > threshold)) {
    return {
      category_threshold:
        "category_threshold and weights cannot exceed the confidence threshold.",
    };
  }
  return {};
};

// indirect-prompt-injection never reads user messages; that is prompt-injection.
const INDIRECT_SCAN_ROLES = [
  "tool",
  "function",
  "system",
  "developer",
  "assistant",
];
const INDIRECT_MAX_SCAN_BYTES = [1 << 10, 16 << 20];
const INDIRECT_ON_OVERSIZE = ["scan_ends", "unavailable"];

const sensitivityError = (config) =>
  "sensitivity" in config &&
  (typeof config.sensitivity !== "string" ||
    !["high", "medium", "low"].includes(config.sensitivity.toLowerCase()))
    ? "Sensitivity must be high, medium or low (case-insensitive)."
    : null;

const indirectConfigErrors = (config) => {
  const errors = {};
  const sensitivity = sensitivityError(config);
  if (sensitivity) errors.sensitivity = sensitivity;
  if ("scan_roles" in config) {
    const roles = config.scan_roles;
    if (!isStringArray(roles)) {
      errors.scan_roles = "scan_roles must be an array of role names.";
    } else if (roles.includes("user")) {
      errors.scan_roles =
        "scan_roles cannot include user. Use Prompt Injection for user messages.";
    } else if (roles.some((role) => !INDIRECT_SCAN_ROLES.includes(role))) {
      errors.scan_roles = `scan_roles must contain only ${INDIRECT_SCAN_ROLES.join(", ")}.`;
    }
  }
  const [low, high] = INDIRECT_MAX_SCAN_BYTES;
  if (
    "max_scan_bytes" in config &&
    (!Number.isInteger(config.max_scan_bytes) ||
      config.max_scan_bytes < low ||
      config.max_scan_bytes > high)
  ) {
    errors.max_scan_bytes = `max_scan_bytes must be a whole number from ${low} to ${high}.`;
  }
  if (
    "on_oversize" in config &&
    !INDIRECT_ON_OVERSIZE.includes(config.on_oversize)
  ) {
    errors.on_oversize = "on_oversize must be scan_ends or unavailable.";
  }
  return errors;
};

export const selectedConfigErrors = (checkName, config, threshold = 0.8) => {
  const name = canonicalCheckName(checkName);
  if (name === "keyword-blocklist") return keywordConfigErrors(config);
  if (!hasBuiltinConfigEditor(name)) return {};
  if (config === undefined) config = {};
  if (!isConfigObject(config))
    return { config: "Config must be a JSON object." };
  const errors = {};
  if (Object.hasOwn(SELECTORS, name)) {
    const { field, values } = SELECTORS[name];
    if (
      field in config &&
      (!isStringArray(config[field]) ||
        config[field].some((item) => !values.includes(item)))
    ) {
      errors[field] = `${field} must be an array of supported detector names.`;
    }
    if (name === "content-moderation" && !errors[field]) {
      Object.assign(errors, moderationErrors(config, threshold));
    }
    if (name === "prompt-injection" && "sensitivity" in config) {
      const sensitivity = sensitivityError(config);
      if (sensitivity) errors.sensitivity = sensitivity;
    }
    if (name === "indirect-prompt-injection") {
      Object.assign(errors, indirectConfigErrors(config));
    }
  } else if (name === "language-detection") {
    if ("allowed_scripts" in config && !isStringArray(config.allowed_scripts)) {
      errors.allowed_scripts = "allowed_scripts must be an array of strings.";
    }
  } else if (name === "topic-restriction") {
    ["allowed_topics", "forbidden_topics"].forEach((field) => {
      if (!(field in config)) return;
      const topics = config[field];
      if (!Array.isArray(topics)) {
        errors[field] = `${field} must be an array of topic objects.`;
      } else if (topics.some((topic) => !isConfigObject(topic))) {
        errors[field] = `${field} must contain only topic objects.`;
      } else if (
        topics.some((topic) => "name" in topic && !isText(topic.name))
      ) {
        errors[field] = `${field} topic name must be a string.`;
      } else if (
        topics.some(
          (topic) =>
            !isStringArray(topic.keywords) || topic.keywords.length === 0,
        )
      ) {
        errors[field] =
          `${field} keywords must be a nonempty array of strings.`;
      }
    });
  } else if (name === "input-validation") {
    ["deny_patterns", "require_patterns"].forEach((field) => {
      if (!(field in config)) return;
      if (!isStringArray(config[field])) {
        errors[field] = `${field} must be an array of strings.`;
        return;
      }
      const error = config[field].map(boundedGoPatternError).find(Boolean);
      if (error) errors[field] = `${field}: ${error}`;
    });
    ["min_message_length", "max_message_length", "max_total_length"].forEach(
      (field) => {
        if (
          field in config &&
          (!Number.isInteger(config[field]) ||
            config[field] < 0 ||
            config[field] >= 2 ** 63)
        ) {
          errors[field] = `${field} must be a nonnegative integer below 2^63.`;
        }
      },
    );
    ["max_message_length", "max_total_length"].forEach((field) => {
      if (
        !errors.min_message_length &&
        !errors[field] &&
        config[field] > 0 &&
        config.min_message_length > config[field]
      ) {
        errors[field] = `min_message_length must not exceed enabled ${field}.`;
      }
    });
  }
  return errors;
};

export const hasNoRestriction = (name, config = {}) => {
  if (Object.keys(selectedConfigErrors(name, config)).length) return false;
  if (name === "language-detection") return !config.allowed_scripts?.length;
  if (name === "topic-restriction")
    return !config.allowed_topics?.length && !config.forbidden_topics?.length;
  return false;
};

export const GUARDRAIL_CHECKS = [
  {
    name: "pii-detection",
    label: "PII Detection",
    icon: "solar:shield-user-linear",
    fields: [PII_REMEDIATION_FIELD],
  },
  {
    name: "content-moderation",
    label: "Content Moderation",
    icon: "solar:shield-check-linear",
  },
  {
    name: "prompt-injection",
    label: "Prompt Injection",
    icon: "solar:shield-warning-linear",
  },
  {
    name: "indirect-prompt-injection",
    label: "Indirect Prompt Injection",
    icon: "solar:shield-warning-linear",
  },
  {
    name: "keyword-blocklist",
    label: "Keyword Blocklist",
    icon: "solar:shield-cross-linear",
    description: "Block prompts containing specific keywords or phrases.",
    fields: [
      {
        key: "words",
        label: "Blocked Keywords",
        type: "multiline-list",
        required: true,
        placeholder: "Enter one keyword or phrase per line",
        helperText:
          "Add one keyword or phrase per line. Commas are also supported.",
      },
    ],
  },
  {
    name: "secret-detection",
    label: "Secret Detection",
    icon: "solar:shield-keyhole-linear",
  },
  {
    name: "topic-restriction",
    label: "Topic Restriction",
    icon: "solar:shield-keyhole-linear",
  },
  {
    name: "language-detection",
    label: "Language Detection",
    icon: "solar:translation-linear",
  },
  {
    name: "input-validation",
    label: "Input Validation",
    icon: "solar:shield-check-linear",
  },
  {
    name: "system-prompt-protection",
    label: "System Prompt Protection",
    icon: "solar:shield-linear",
  },
  {
    name: "hallucination-detection",
    label: "Hallucination Detection",
    icon: "solar:shield-linear",
  },
  {
    name: "data-leakage-prevention",
    label: "Data Leakage Prevention",
    icon: "solar:shield-cross-linear",
  },
];
