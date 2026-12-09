import { parsePills } from "src/sections/common/Results/filterPills";
import { parseExpression } from "src/sections/common/filters/expressionParser";

// Keep this predicate in sync with Side by side's workspaceModel.
export const LEGACY_PREFIX = "legacy:";
export const isLegacyId = (id) => String(id ?? "").startsWith(LEGACY_PREFIX);

export const hasLegacyRuns = (runIds) => (runIds ?? []).some(isLegacyId);

const trimRunId = (value) => (typeof value === "string" ? value.trim() : "");

// The Results filter grammar uses calls such as eq(run_id, "…") and
// in(run_id, ["…", "…"]), possibly nested in and(...). Keep quoted strings
// intact, so text resembling a predicate inside another operand is not read
// as one. The backend still owns validation of the expression itself.
function hasLegacyFilterRun(filter) {
  const tokens =
    filter?.match(/"(?:\\[\s\S]|[^"\\])*(?:"|$)|[\w.-]+|[^\s]/g) ?? [];
  for (let i = 2; i < tokens.length - 2; i += 1) {
    if (
      tokens[i] !== "run_id" ||
      tokens[i - 1] !== "(" ||
      !/^[a-z_]\w*$/i.test(tokens[i - 2]) ||
      tokens[i + 1] !== ","
    )
      continue;
    const start = i + 2;
    let end = start + 1;
    if (tokens[start] === "[") {
      // Scan scalar array entries; do not swallow another call or expression.
      while (/^("|,)/.test(tokens[end] ?? "")) end += 1;
      if (tokens[end] !== "]") continue;
      end += 1;
    }
    if (tokens[end] !== ")") continue;
    try {
      const value = JSON.parse(tokens.slice(start, end).join(""));
      const ids = Array.isArray(value) ? value : [value];
      if (hasLegacyRuns(ids.map(trimRunId))) return true;
    } catch {
      // Invalid typed filters keep their ordinary validation path.
    }
  }
  return false;
}

function expressionRunRefs(expression) {
  const parsed = parseExpression(String(expression ?? ""));
  if (!parsed.ast) return [];
  const refs = [];
  const visit = (node) => {
    if (!node || typeof node !== "object") return;
    if (node.t === "field" && node.run?.kind === "run")
      refs.push(trimRunId(node.run.ref));
    Object.values(node).forEach((value) => {
      if (Array.isArray(value)) value.forEach(visit);
      else visit(value);
    });
  };
  visit(parsed.ast);
  return refs;
}

/** Null for native routes; otherwise only explicit `runs` can offer a solo run. */
export function classifyLegacyCompare(search) {
  const params = new URLSearchParams(search);
  // Read the whole decoded list, before the Results view's eight-run cap.
  const runs = (params.get("runs") ?? "")
    .split(",")
    .map(trimRunId)
    .filter(Boolean);
  const nativeRunIds = runs.filter((id) => !isLegacyId(id));
  const otherRunIds = [params.get("baseline"), params.get("cand")];
  for (const pill of parsePills(params.get("filters"))) {
    // parsePills retains `run` only on run-scoped types. Preference also
    // permits a preferred run id as its value, in addition to A/B/tie/none.
    otherRunIds.push(pill.run);
    if (pill.type === "expression")
      otherRunIds.push(...expressionRunRefs(pill.expr));
    if (pill.type === "pref") otherRunIds.push(pill.value);
  }
  return nativeRunIds.length !== runs.length ||
    hasLegacyRuns(otherRunIds.map(trimRunId)) ||
    hasLegacyFilterRun(params.get("filter"))
    ? { nativeRunIds }
    : null;
}
