import { humanizeId } from "src/sections/agent-playground/connect/frameworkLabels";

const PURPOSE_LABELS = {
  target_provider: "Key for the agent's provider",
  simulator_provider: "Key for the simulator",
  api_key: "API key",
};

const SHOWN_NAMES = 3;

export const DISABLED_FALLBACK = "Finish the checks above to continue";

const isId = (value) => /^[a-z0-9]+(?:_[a-z0-9]+)*$/.test(String(value ?? ""));

export const purposeLabel = (purpose) =>
  PURPOSE_LABELS[purpose] ||
  (isId(purpose) ? humanizeId(purpose) : purpose || "");

export const rejectedDetail = (label) =>
  `${label || "The provider"} rejected this key. Paste a new value.`;

export const requirementDetail = (item, rejectedBy) => {
  const name = item?.environment_name;
  if (name && rejectedBy?.[name] !== undefined) {
    return rejectedDetail(rejectedBy[name]);
  }
  if (item?.status === "missing" && item.message) return item.message;
  const purpose = purposeLabel(item?.purpose);
  return item?.required === false ? `${purpose} (optional)` : purpose;
};

export const missingRequiredNames = (result) => [
  ...new Set(
    (result?.credentials?.requirements || [])
      .filter(
        (item) =>
          item?.required && item.status === "missing" && item.environment_name,
      )
      .map((item) => String(item.environment_name)),
  ),
];

export const missingKeysHint = (names) => {
  if (!names?.length) return null;
  const shown = names.slice(0, SHOWN_NAMES).join(", ");
  const more =
    names.length > SHOWN_NAMES ? ` +${names.length - SHOWN_NAMES} more` : "";
  return `Add the required keys to connect and build: ${shown}${more}`;
};

export const unmetChoices = (result) =>
  (result?.credentials?.credential_choices || []).filter(
    (choice) => choice && !choice.satisfied && choice.options?.length,
  );

export const choiceKeysHint = (choice) =>
  `Add at least one of ${(choice?.options || [])
    .map((option) => option.join(" + "))
    .join(" or ")} to connect and build`;

export const rejectedKeysHint = (rejectedBy) => {
  const names = Object.keys(rejectedBy || {});
  if (!names.length) return null;
  const byLabel = new Map();
  names.forEach((name) => {
    const label = rejectedBy[name] || "The provider";
    byLabel.set(label, [...(byLabel.get(label) || []), name]);
  });
  const said = [...byLabel]
    .map(([label, rejected]) => `${label} rejected ${rejected.join(", ")}.`)
    .join(" ");
  return `${said} ${names.length === 1 ? "Paste a new value." : "Paste new values."}`;
};

export const failedKeysHint = (probes) => {
  if (!probes?.length) return null;
  const said = [
    ...new Set(
      probes.map((probe) => {
        const text = String(
          probe.message ||
            `${probe.label || "The provider"} couldn't check ${(probe.aliases || []).join(", ")}`,
        ).trim();
        return text.endsWith(".") ? text : `${text}.`;
      }),
    ),
  ].join(" ");
  return `${said} Fix the value and run preflight again.`;
};

export const keysNotCheckedText = (names) =>
  `Keys not checked${names?.length ? `: ${names.join(", ")}` : ""}. We couldn't verify them with the provider. You can still continue.`;

export const ENV_ACTION_LABELS = {
  paste: "Paste .env",
  upload: "Upload .env",
  credentialFile: "Upload credential file",
  add: "Add a value",
};

const envActions = (withCredentialFile) => {
  const labels = [
    ENV_ACTION_LABELS.paste,
    ENV_ACTION_LABELS.upload,
    ...(withCredentialFile ? [ENV_ACTION_LABELS.credentialFile] : []),
  ];
  return `${labels.join(", ")} or ${ENV_ACTION_LABELS.add}`;
};

export const envValuesNote = ({ found, withCredentialFile }) =>
  found
    ? `We found these keys in your agent's code. If your agent needs other keys to run, add them with ${envActions(withCredentialFile)}.`
    : `We didn't find any keys in your agent's code. If your agent needs keys to run, add them with ${envActions(withCredentialFile)}.`;

export const NAME_FIRST_REASON =
  "Name the agent, then preflight checks it and its values.";

export const PREFLIGHT_VERDICT = {
  PASS: "pass",
  WARN: "warn",
  BLOCK: "block",
};

const ensureSentence = (value) => {
  const text = String(value || "").trim();
  if (!text) return "";
  return /[.!?]$/.test(text) ? text : `${text}.`;
};

export const preflightVerdictOf = (result) => {
  const raw = String(result?.verdict || "")
    .trim()
    .toLowerCase();
  if (
    raw === PREFLIGHT_VERDICT.PASS ||
    raw === PREFLIGHT_VERDICT.WARN ||
    raw === PREFLIGHT_VERDICT.BLOCK
  ) {
    return raw;
  }
  if (result?.ready_to_submit === false || result?.state === "failed") {
    return PREFLIGHT_VERDICT.BLOCK;
  }
  const hasWarn =
    (result?.warnings || []).length > 0 ||
    (result?.checks || []).some(
      (check) => check?.status === "warning" || check?.status === "warn",
    );
  return hasWarn ? PREFLIGHT_VERDICT.WARN : PREFLIGHT_VERDICT.PASS;
};

export const formatWarningLine = (warning) => {
  if (!warning) return "";
  const message = ensureSentence(
    warning.message || warning.detail || warning.code,
  );
  const fix = ensureSentence(
    warning.fix_suggestion ||
      warning.fixSuggestion ||
      warning.fix ||
      "Review detected settings before building.",
  );
  return [message, fix].filter(Boolean).join(" ");
};

export const formatBlockReason = (block) => {
  if (!block) return "";
  const message = ensureSentence(
    block.message || block.detail || "This source cannot be run as configured.",
  );
  const fix = ensureSentence(
    block.fix_suggestion ||
      block.fixSuggestion ||
      block.fix ||
      "Resolve the blocking issue and run preflight again.",
  );
  return `${message} Next step: ${fix}`;
};

export const preflightWarnings = (result) =>
  (result?.warnings || []).filter(Boolean).map((item) => {
    const fixSuggestion = String(
      item.fix_suggestion ||
        item.fixSuggestion ||
        item.fix ||
        "Review detected settings before building.",
    ).trim();
    return {
      code: String(item.code || "warning"),
      message: String(item.message || ""),
      fixSuggestion,
      evidence: Array.isArray(item.evidence) ? item.evidence : [],
      line: formatWarningLine({ ...item, fix_suggestion: fixSuggestion }),
    };
  });

export const preflightBlocks = (result) =>
  (result?.blocks || []).filter(Boolean).map((item) => {
    const fixSuggestion = String(
      item.fix_suggestion ||
        item.fixSuggestion ||
        item.fix ||
        "Fix the blocking issue and run preflight again.",
    ).trim();
    return {
      code: String(item.code || "blocked"),
      message: String(item.message || ""),
      fixSuggestion,
      evidence: Array.isArray(item.evidence) ? item.evidence : [],
      line: formatBlockReason({ ...item, fix_suggestion: fixSuggestion }),
    };
  });

export const missingEnvPromptCopy = (result) => {
  const prompt = result?.missing_env_prompt || {};
  const required = [
    ...new Set(
      (Array.isArray(prompt.required) && prompt.required.length
        ? prompt.required
        : missingRequiredNames(result)
      )
        .map(String)
        .filter(Boolean),
    ),
  ];
  const groups = Array.isArray(prompt.either_or_groups)
    ? prompt.either_or_groups.filter(
        (grp) => Array.isArray(grp) && grp.length >= 2,
      )
    : unmetChoices(result).map((choice) =>
        (choice.options || []).map((opt) =>
          Array.isArray(opt) ? opt.join(" + ") : String(opt),
        ),
      );
  if (!required.length && !groups.length) return null;
  const segments = [];
  if (required.length) {
    const shown = required.slice(0, SHOWN_NAMES).join(", ");
    const more =
      required.length > SHOWN_NAMES
        ? ` +${required.length - SHOWN_NAMES} more`
        : "";
    segments.push(`${shown}${more}`);
  }
  groups.slice(0, 2).forEach((grp) => {
    segments.push(`one of ${grp.join(" or ")}`);
  });
  return `Scan complete — fill in ${segments.join(" and ")} before starting a build (non-blocking at scan time).`;
};

export const verdictSummaryCopy = (result) => {
  const verdict = preflightVerdictOf(result);
  if (verdict === PREFLIGHT_VERDICT.BLOCK) {
    const first = preflightBlocks(result)[0];
    return first
      ? first.line
      : "This run is blocked because the source or credentials cannot work as configured.";
  }
  if (verdict === PREFLIGHT_VERDICT.WARN) {
    const first = preflightWarnings(result)[0];
    if (first) return first.line;
    const envPrompt = missingEnvPromptCopy(result);
    return (
      envPrompt ||
      "Preflight completed with warnings. Review detected settings or proceed to build."
    );
  }
  const envPrompt = missingEnvPromptCopy(result);
  return envPrompt || "Preflight passed. Ready to build and run.";
};
