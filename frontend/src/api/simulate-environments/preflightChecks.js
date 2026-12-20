export const PREFLIGHT_MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

export const PREFLIGHT_CHECK_LABELS = {
  "source.language": "Language",
  "source.secret_in_repo": "Committed secrets",
  "source.subfolder": "Agent folder",
  "source.env_reads": "Environment variables",
  "source.entrypoints": "Entrypoints",
  credentials_present: "Required credentials",
  credentials_valid: "Credential verification",
};

export const PREFLIGHT_REASON_COPY = {
  language_unsupported:
    "We can build Python and Node.js agents; this repository uses an unsupported language.",
  secret_in_repo:
    "A secret-looking value is committed in this repository. Remove it and rotate the key.",
  source_folder_unusable:
    "The folder you picked doesn't contain an agent we can build.",
  source_unreachable:
    "We couldn't read the repository. Check the URL and access.",
  credential_unverifiable:
    "This key couldn't be verified automatically. We'll use it when the build runs.",
  credentials_missing: "A required credential wasn't provided.",
  credentials_rejected: "A credential was rejected by the provider.",
  env_vars_detected: "Your code reads an environment variable that isn't set.",
  env_var_missing: "Your code reads an environment variable that isn't set.",
  entrypoint_ambiguous: "We found more than one way to start your agent.",
  entry_path_invalid: "The entry file path can't be used.",
  entry_outside_folder: "The entry file is outside the agent's folder.",
  entry_is_folder: "The entry file is a folder, not a file.",
  entry_not_found: "We can't find the entry file in the source.",
  entry_not_code: "The entry file may not start the agent.",
  entry_unverified: "We couldn't read the source to check the entry file.",
  voice_transport_unsupported:
    "This agent's voice transport isn't one we can connect to yet.",
  chat_ingress_unsupported:
    "We couldn't find a chat endpoint we know how to call.",
};

export const PREFLIGHT_STATUS_RANK = { block: 0, warn: 1, pass: 2, skipped: 3 };

export function hasBlockingPreflightCheck(result) {
  return (result?.checks || []).some((check) => check?.status === "block");
}

export function normalizePreflightResult(result) {
  if (!result || typeof result !== "object") return result;
  const blocked = hasBlockingPreflightCheck(result);
  return {
    ...result,
    ...(blocked ? { ready_to_submit: false } : {}),
  };
}

export function normalizePreflightCheckStatus(raw) {
  if (raw === "block" || raw === "failed" || raw === "error") {
    return {
      status: "block",
      role: "danger",
      word: raw === "block" ? "Blocked" : "Failed",
      ok: false,
    };
  }
  if (raw === "warn" || raw === "warning") {
    return { status: "warn", role: "warning", word: "Warning", ok: true };
  }
  if (raw === "pass" || raw === "passed" || raw === "ok") {
    return { status: "pass", role: "success", word: "Pass", ok: true };
  }
  return {
    status: "skipped",
    role: "neutral",
    word: "Skipped",
    ok: true,
  };
}

export function formatPreflightEvidence(evidence) {
  if (!Array.isArray(evidence)) return [];
  return evidence
    .map((entry) => {
      if (typeof entry === "string") return entry;
      if (!entry || typeof entry !== "object" || !entry.path) return null;
      return entry.line != null ? `${entry.path}:${entry.line}` : entry.path;
    })
    .filter(Boolean);
}

export function formatPreflightElapsed(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `Checked in ${Math.round(ms)} ms`;
  return `Checked in ${(ms / 1000).toFixed(1)} s`;
}

function humanizeCheckId(id) {
  if (!id) return "Check";
  const cleaned = String(id)
    .replace(/^source\./, "")
    .replace(/[._-]+/g, " ")
    .trim();
  return cleaned ? cleaned[0].toUpperCase() + cleaned.slice(1) : "Check";
}

export function normalizePreflightCheck(check, index) {
  const normalized = normalizePreflightCheckStatus(check?.status);
  const reasonCopy = check?.reason_code
    ? PREFLIGHT_REASON_COPY[check.reason_code]
    : null;
  return {
    key: `check:${check?.id || check?.reason_code || index}:${index}`,
    id: check?.id || null,
    label:
      check?.label ||
      PREFLIGHT_CHECK_LABELS[check?.id] ||
      humanizeCheckId(check?.id || check?.reason_code),
    detail: check?.detail || reasonCopy || "",
    fix: check?.fix || null,
    reasonCode: check?.reason_code || null,
    evidence: formatPreflightEvidence(check?.evidence),
    status: normalized.status,
    role: normalized.role,
    word: normalized.word,
    ok: normalized.ok,
  };
}
