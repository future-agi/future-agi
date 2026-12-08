import { LIMITS } from "src/sections/skills/constants";

// File-text search sends the phrase as a query parameter on the skills list.
// Build with VITE_SKILL_CONTENT_SEARCH=on only for a deployment whose ingress
// and APM logs drop that query string; the browser cannot check this.
export const contentSearchEnabled = () =>
  import.meta.env.VITE_SKILL_CONTENT_SEARCH === "on";

const UUID = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;

// Mirrors limits.clean_content_query: no control characters anywhere, then
// 3–128 characters (code points, as Python counts them) once trimmed.
export const validContentSearch = (text) => {
  if (/\p{Cc}/u.test(text)) return false;
  const size = Array.from(text.trim()).length;
  return size >= LIMITS.MIN_CONTENT_QUERY && size <= LIMITS.MAX_CONTENT_QUERY;
};

export const validLoadDays = (days) =>
  /^\d{1,2}$/.test(days) &&
  Number(days) >= 1 &&
  Number(days) <= LIMITS.MAX_NO_LOAD_DAYS;

// The evidence filters that live in the URL. File text is never one of them:
// it stays in memory, so the phrase never reaches the address bar or history.
export const EVIDENCE_URL_PARAMS = [
  "latest_test_failed",
  "no_runtime_load_days",
  "regressed_after_last_label_move",
  "used_by_agent_id",
];

/**
 * The evidence part of the list request. Only values the API accepts are
 * sent, so a half-typed filter never returns a 400. The load-based filters
 * need recorded loads, so they apply only while skill traces are on.
 */
export function evidenceParams(params, { traces, content }) {
  const days = params.get("no_runtime_load_days") || "";
  const agent = params.get("used_by_agent_id") || "";
  return {
    ...(contentSearchEnabled() && validContentSearch(content)
      ? { contentSearch: content.trim() }
      : {}),
    ...(params.get("latest_test_failed") === "true"
      ? { latestTestFailed: true }
      : {}),
    ...(traces && validLoadDays(days)
      ? { noRuntimeLoadDays: Number(days) }
      : {}),
    ...(traces && params.get("regressed_after_last_label_move") === "true"
      ? { regressedAfterLastLabelMove: true }
      : {}),
    ...(UUID.test(agent) ? { usedByAgentId: agent } : {}),
  };
}
