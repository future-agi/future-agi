import { announceDraftsChanged } from "src/sections/agent-playground/connect/connectDraft";

const PREFIX = "environments.build.";

export const BUILD_PARAM = "build";
// New build on a stopped build: the stopped environment to offer to delete, and
// the agent type to open the form on.
export const REPLACES_PARAM = "replaces";
export const BUILD_AGENT_TYPE_PARAM = "agentType";
export const AGENT_WAY_PREFIX = "agent:";

export const buildDraftKey = (way, part) => `${PREFIX}${way}.${part}`;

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
  const prefix = way ? `${PREFIX}${way}.` : PREFIX;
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
  /(KEY|SECRET|TOKEN|PASSWORD|PASS|DSN|CREDENTIAL|AUTH)/i;

export const isSecretEnvName = (name) =>
  SECRET_ENV_NAME.test(String(name || ""));

// Keep plain environment values in sessionStorage so a page reload does not
// silently wipe them, while never persisting secret values and recording which
// secret fields had been filled so the form can prompt the user to re-enter them.
export function splitEnvDraftValues(values) {
  const plainValues = {};
  const filledSecretNames = [];
  if (!values || typeof values !== "object") {
    return { plainValues, filledSecretNames };
  }
  Object.entries(values).forEach(([name, raw]) => {
    const text = String(raw ?? "");
    if (!text.trim()) return;
    if (isSecretEnvName(name)) {
      filledSecretNames.push(name);
    } else {
      plainValues[name] = text;
    }
  });
  return { plainValues, filledSecretNames };
}
