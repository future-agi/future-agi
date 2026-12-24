// Backend error text and its mapping onto config fields.
import { parsePath } from "src/sections/common/Values/faPath";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

// One 400 text may list several `path: message` pairs, so it may run longer
// than the default cap of the shared safe-message filter.
const CONFIG_ERROR_MAX_LENGTH = 1000;

/** Showable text of a rejected node create / PATCH, or "" (safe filter). */
export const nodeErrorText = (error) =>
  getSafeActionErrorMessage(error, "", {
    maxLength: CONFIG_ERROR_MAX_LENGTH,
  });

/**
 * FA path (`branches[0].conditions[1].left`) → react-hook-form name under
 * `base` (`config.branches.0.conditions.1.left`), or null when it is not a
 * plain key/index path.
 */
export function issuePathToFieldName(path, base = "config") {
  if (typeof path !== "string" || !path || path === "value") return base;
  const parsed = parsePath(path);
  if (!parsed.ok) return null;
  const parts = [];
  if (parsed.column) parts.push(parsed.column);
  for (const step of parsed.steps) {
    if (step.type === "key") parts.push(step.key);
    else if (step.type === "index" && step.index >= 0) parts.push(step.index);
    else return null;
  }
  return parts.length ? [base, ...parts].join(".") : base;
}

// `path: message` pairs; several are joined by a space in one 400 text.
const PATH_AT =
  /(^|\s)([A-Za-z_][A-Za-z0-9_]*(?:\[\d+\]|\.[A-Za-z_][A-Za-z0-9_]*)*):\s/g;

/**
 * Split a backend 400 text into field errors (path → message) and the rest.
 * A path counts only when its first key is a property of the config schema.
 * @returns {{fields: {path: string, message: string}[], general: string[]}}
 */
export function splitConfigErrors(text, configSchema) {
  const result = { fields: [], general: [] };
  if (typeof text !== "string" || !text.trim()) return result;
  const known = new Set(Object.keys(configSchema?.properties ?? {}));
  const marks = [];
  for (const match of text.matchAll(PATH_AT)) {
    const path = match[2];
    const head = path.split(/[.[]/)[0];
    if (!known.has(head)) continue;
    marks.push({
      path,
      start: match.index + match[1].length,
      bodyStart: match.index + match[0].length,
    });
  }
  if (!marks.length) {
    result.general.push(text.trim());
    return result;
  }
  const lead = text.slice(0, marks[0].start).trim();
  if (lead) result.general.push(lead);
  marks.forEach((mark, i) => {
    const end = i + 1 < marks.length ? marks[i + 1].start : text.length;
    const message = text.slice(mark.bodyStart, end).trim();
    result.fields.push({ path: mark.path, message: message || "is invalid" });
  });
  return result;
}
