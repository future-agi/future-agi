import { announceDraftsChanged } from "src/sections/agent-playground/connect/connectDraft";

const PREFIX = "environments.build.";

export const BUILD_PARAM = "build";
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
