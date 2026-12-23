// The eval picker's result → one evaluator of an eval step's config
// (`{key, eval_template_id, version_number, mapping, model, params,
// pass_threshold}`). An eval step runs single evals with their model, params
// and pass threshold only, so anything else the picker can set is refused.
import { sanitizeEvalMapping } from "src/sections/common/EvalPicker/serializeEvalConfig";

// The server owns the key rules (templates/eval_node.py) and serves them in
// the form schema; without them only the server checks. Slugs are cut to the
// key length the server allows.
const KEY_MAX_LENGTH = 40;

const isObject = (v) => !!v && typeof v === "object" && !Array.isArray(v);
const hasEntries = (v) =>
  Array.isArray(v) ? v.length > 0 : isObject(v) && Object.keys(v).length > 0;

const toRegExp = (pattern) => {
  if (typeof pattern !== "string") return null;
  try {
    return new RegExp(pattern, "u");
  } catch {
    return null;
  }
};

/** Key rules of the served evaluator item schema. */
export function keyRulesOf(itemSchema) {
  const key = itemSchema?.properties?.key;
  return {
    pattern: toRegExp(key?.pattern),
    reserved: typeof key?.not?.const === "string" ? key.not.const : null,
  };
}

/** A lower-case slug of `name` that starts with a letter. */
export function slugKey(name) {
  let slug = String(name ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  if (!/^[a-z]/.test(slug)) slug = `eval_${slug}`.replace(/_+$/, "");
  return slug.slice(0, KEY_MAX_LENGTH).replace(/_+$/, "") || "eval";
}

/** `base`, or `base_2`, `base_3`… — the first one not taken or reserved. */
export function uniqueKey(base, taken, reserved = null) {
  const used = new Set(taken);
  if (!used.has(base) && base !== reserved) return base;
  for (let n = 2; ; n += 1) {
    const suffix = `_${n}`;
    const candidate = `${base.slice(0, KEY_MAX_LENGTH - suffix.length)}${suffix}`;
    if (!used.has(candidate) && candidate !== reserved) return candidate;
  }
}

/** Why `key` can't name an evaluator, or null. */
export function keyError(key, takenByOthers, rules = keyRulesOf()) {
  if (typeof key !== "string" || !key) return "Name this evaluator.";
  if (rules.pattern && !rules.pattern.test(key))
    return "Use lower-case letters, digits and _, starting with a letter (at most 40).";
  if (key === rules.reserved) return `"${key}" is reserved.`;
  if (takenByOthers.includes(key)) return "Another evaluator has this name.";
  return null;
}

// The version the picker names ("Latest" is the newest, as the other hosts
// pin it); none picked runs the eval's default, which the server pins on save.
const versionNumberOf = (pick) => {
  if (Number.isInteger(pick?.versionNumber)) return pick.versionNumber;
  const match = /^v(\d+)$/.exec(String(pick?.versionPin ?? ""));
  return match ? Number(match[1]) : null;
};

const UNSUPPORTED = [
  ["knowledge_bases", "knowledge bases"],
  ["tools", "tools"],
  ["mcp_connectors", "connectors"],
];

/**
 * Map a picker result to an evaluator. An edit passes `key`, so the output
 * port (and what downstream steps read) keeps its name.
 * @returns {{evaluator: object} | {error: string}}
 */
export function evaluatorFromPick(pick, takenKeys = [], itemSchema, key) {
  if (!pick?.templateId) return { error: "Pick an evaluation first." };
  if (pick.templateType === "composite")
    return { error: "Composite evaluations can't run in an agent step." };
  const unsupported = UNSUPPORTED.filter(([field]) =>
    hasEntries(pick[field]),
  ).map(([, label]) => label);
  if (pick.check_internet === true) unsupported.push("internet search");
  if (unsupported.length)
    return {
      error: `An agent step can't use ${unsupported.join(", ")}. Turn them off to add this evaluation.`,
    };

  const { reserved } = keyRulesOf(itemSchema);
  const evaluator = {
    // Named after the eval template; the picker's own name is a dated
    // instance name.
    key:
      key ?? uniqueKey(slugKey(pick.evalTemplate?.name), takenKeys, reserved),
    eval_template_id: pick.templateId,
    version_number: versionNumberOf(pick),
    mapping: sanitizeEvalMapping(pick.mapping),
  };
  if (typeof pick.model === "string" && pick.model.trim())
    evaluator.model = pick.model;
  if (hasEntries(pick.params)) evaluator.params = pick.params;
  if (typeof pick.pass_threshold === "number")
    evaluator.pass_threshold = pick.pass_threshold;
  return { evaluator };
}

/** Upstream variables (`Node.port`, graph inputs) as picker columns. */
export const pickerColumnsOf = (options) =>
  (options || [])
    .map((option) => option?.value)
    .filter((value) => typeof value === "string" && value)
    .map((value) => ({ field: value, headerName: value }));

/**
 * A saved evaluator as the picker reopens it: the template, its pinned
 * version, mapping, model, params and pass threshold.
 */
export function pickerEvalOf(evaluator, name) {
  const id = evaluator?.eval_template_id;
  const runConfig = {};
  if (evaluator?.version_number)
    runConfig.version_pin = `v${evaluator.version_number}`;
  if (evaluator?.model) runConfig.model = evaluator.model;
  if (evaluator?.params) runConfig.params = evaluator.params;
  if (typeof evaluator?.pass_threshold === "number")
    runConfig.pass_threshold = evaluator.pass_threshold;
  return {
    id,
    templateId: id,
    template_id: id,
    ...(name && { name }),
    mapping: evaluator?.mapping || {},
    ...(evaluator?.model && { model: evaluator.model }),
    ...(evaluator?.params && { params: evaluator.params }),
    ...(typeof evaluator?.pass_threshold === "number" && {
      pass_threshold: evaluator.pass_threshold,
    }),
    run_config: runConfig,
  };
}
