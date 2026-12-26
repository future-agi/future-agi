import { announceDraftsChanged } from "src/sections/agent-playground/connect/connectDraft";

const PREFIX = "environments.build.";

export const BUILD_PARAM = "build";
// New build on a stopped build: the stopped environment to offer to delete, and
// the agent type to open the form on.
export const REPLACES_PARAM = "replaces";
export const BUILD_AGENT_TYPE_PARAM = "agentType";
export const AGENT_WAY_PREFIX = "agent:";

function currentDraftScope() {
  try {
    const orgId = sessionStorage.getItem("workspaceOrgId") || "";
    const workspaceId = sessionStorage.getItem("workspaceId") || "";
    if (orgId || workspaceId) {
      return `${orgId}:${workspaceId}.`;
    }
  } catch {
    // Ignore storage access errors.
  }
  return "";
}

export const buildDraftKey = (way, part) =>
  `${PREFIX}${currentDraftScope()}${way}.${part}`;

export function readBuildDraft(key) {
  try {
    const raw = sessionStorage.getItem(key);
    const draft = raw ? JSON.parse(raw) : null;
    return draft && typeof draft === "object" ? draft : null;
  } catch {
    return null;
  }
}

export function saveBuildDraft(key, draft) {
  try {
    sessionStorage.setItem(key, JSON.stringify(draft));
    return true;
  } catch {
    return false;
  }
}

export function clearBuildDraft(key) {
  try {
    sessionStorage.removeItem(key);
    return true;
  } catch {
    return false;
  }
}

export function clearBuildDrafts(way, keep = []) {
  const prefix = way ? `${PREFIX}${currentDraftScope()}${way}.` : PREFIX;
  const kept = new Set(keep.map((part) => `${prefix}${part}`));
  try {
    Object.keys(sessionStorage)
      .filter((key) => key.startsWith(prefix) && !kept.has(key))
      .forEach((key) => sessionStorage.removeItem(key));
    announceDraftsChanged();
    return true;
  } catch {
    return false;
  }
}

export const SECRET_ENV_NAME =
  /(KEY|SECRET|TOKEN|PASSWORD|PASS|PWD|DSN|CREDENTIAL|AUTH|DATABASE_URL|CONN|PAT|JWT|COOKIE|SESSION|WEBHOOK)/i;

// Strict allowlist of non-secret configuration variable names/suffixes that
// are safe to keep in sessionStorage across a page reload.
export const ALLOWLISTED_NON_SECRET_ENV_NAME =
  /^(NODE_ENV|LOG_LEVEL|DEBUG|VERBOSE|PORT|HOST|TZ|TIMEZONE|LOCALE|ENVIRONMENT|ENV|REGION|MODEL)$|_(FILE|PATH|DIR|MODEL|MODE|LEVEL|HOST|PORT|REGION|ENV|ENVIRONMENT|TIMEOUT|LIMIT|COUNT|SIZE|FLAG|ENABLED|DEBUG|VERBOSE|FORMAT|LOCALE|TZ|TIMEZONE|NAME|VERSION|STAGE)$/i;

const EMBEDDED_URI_CREDENTIALS = /:\/\/[^\s/]*@/;

export const isSecretEnvName = (name) =>
  SECRET_ENV_NAME.test(String(name || ""));

export const isPersistableEnvEntry = (name, value, nonSecretNames = null) => {
  const key = String(name || "").trim();
  const text = String(value ?? "");
  if (!key || !text.trim()) return false;
  if (isSecretEnvName(key)) return false;
  if (EMBEDDED_URI_CREDENTIALS.test(text)) return false;
  if (nonSecretNames && nonSecretNames.has(key)) return true;
  return ALLOWLISTED_NON_SECRET_ENV_NAME.test(key);
};

// Keep only allowlisted non-secret environment values in sessionStorage so a
// page reload does not silently wipe them, while never persisting secrets,
// credentials, or unrecognized variables and recording their names so the form
// can prompt the user to re-enter them.
export function splitEnvDraftValues(values, { nonSecretNames = null } = {}) {
  const plainValues = {};
  const filledSecretNames = [];
  if (!values || typeof values !== "object") {
    return { plainValues, filledSecretNames };
  }
  const explicitAllow =
    nonSecretNames instanceof Set
      ? nonSecretNames
      : Array.isArray(nonSecretNames)
        ? new Set(nonSecretNames)
        : null;
  Object.entries(values).forEach(([name, raw]) => {
    const text = String(raw ?? "");
    if (!text.trim()) return;
    if (isPersistableEnvEntry(name, text, explicitAllow)) {
      plainValues[name] = text;
    } else {
      filledSecretNames.push(name);
    }
  });
  return { plainValues, filledSecretNames };
}
