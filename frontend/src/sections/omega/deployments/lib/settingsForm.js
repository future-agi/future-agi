// The Settings step of the wizard: deployment name, plain environment
// variables and secret references, validated with the rules EE applies
// (packages/server/src/workspace/project-deployments/{types,request}.ts).

import { injectionNameProblem, isExpired } from "./vaultNames";
import { scalingProblems, tracingProblems } from "./scalingTracing";

// EE's vault resolves only upper-case injection names (rules in vaultNames.js).
export { SECRET_NAME_PATTERN } from "./vaultNames";
export const NAME_PATTERN = /^[a-z][a-z0-9-]{0,39}$/;
export const ENV_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;
export const RESERVED_ENV_NAMES = [
  "OMEGA_SERVE_TOKEN",
  "OMEGA_DEPLOY_NAME",
  "OMEGA_DEPLOY_REVISION",
];
const MAX_ENV = 128;
const MAX_SECRETS = 64;
const MAX_VALUE_BYTES = 32 * 1024;

/** What EE shows instead of a variable's value. It is never a value itself. */
export const MASKED_VALUE = "[redacted]";

export function nameProblem(name) {
  if (!name) return "Name the deployment.";
  if (!NAME_PATTERN.test(name))
    return "Use lowercase letters, digits and dashes, starting with a letter (at most 40).";
  return null;
}

export function envNameProblem(name) {
  if (!ENV_NAME_PATTERN.test(name))
    return "Letters, digits and _ only, not starting with a digit.";
  if (RESERVED_ENV_NAMES.includes(name))
    return `${name} is set by the deployment itself.`;
  return null;
}

function envValueProblem(value) {
  if (value === MASKED_VALUE)
    return `${MASKED_VALUE} only stands for a hidden value. Type the real one.`;
  if (new TextEncoder().encode(value).length > MAX_VALUE_BYTES)
    return "Values are at most 32 KB.";
  if (value.includes("\0")) return "Values cannot hold a NUL character.";
  return null;
}

/** Rows [{ key, value }] -> { env, problems: { [rowIndex]: message } } */
export function envFromRows(rows, secretRefs = []) {
  const env = {};
  const problems = {};
  rows.forEach((row, index) => {
    const key = row.key.trim();
    if (!key && !row.value) return;
    const problem =
      (!key && "Add a name for this value.") ||
      envNameProblem(key) ||
      (Object.hasOwn(env, key) && `${key} is listed twice.`) ||
      (secretRefs.includes(key) && `${key} is also picked as a secret.`) ||
      envValueProblem(row.value);
    if (problem) problems[index] = problem;
    else env[key] = row.value;
  });
  if (Object.keys(env).length > MAX_ENV)
    problems.form = `At most ${MAX_ENV} variables.`;
  return { env, problems };
}

/**
 * What a new revision does with one variable of the deployment: "kept",
 * "changed" (a value typed for it), "removed", "typed" (the person added a row
 * of the same name, which wins) or "missing" (the engine cannot keep it, so its
 * value is needed). `variable` is { name, choice, value } from lib/redeploy.js.
 */
export function variableState({ name, choice }, { keepsEnv, typedNames }) {
  if (typedNames.includes(name)) return "typed";
  if (choice === "remove") return "removed";
  if (choice === "change") return "changed";
  return keepsEnv ? "kept" : "missing";
}

export const typedNamesOf = (rows) =>
  rows.map((row) => row.key.trim()).filter(Boolean);

/** The deployment's own variables -> { env, keepEnv, problems: { [name] } } */
function envFromVariables(variables, { keepsEnv, rows, secretRefs }) {
  const env = {};
  const keepEnv = [];
  const problems = {};
  const typedNames = typedNamesOf(rows);
  for (const variable of variables) {
    const { name, value } = variable;
    const state = variableState(variable, { keepsEnv, typedNames });
    if (state === "typed" || state === "removed") continue;
    const problem =
      (secretRefs.includes(name) &&
        `${name} is also picked as a secret. Remove one of the two.`) ||
      (state !== "kept" &&
        (value === ""
          ? keepsEnv
            ? "Type the new value, or keep the old one."
            : "Type its value again, or remove it."
          : envValueProblem(value)));
    if (problem) problems[name] = problem;
    else if (state === "kept") keepEnv.push(name);
    else env[name] = value;
  }
  return { env, keepEnv, problems };
}

/** Why EE would refuse to inject this name, or null (see vaultNames.js). */
function unusableReason(name, matches, now) {
  const fromName = injectionNameProblem(name);
  if (fromName) return fromName;
  if (matches.length > 1)
    return "More than one active credential has this name.";
  if (isExpired(matches[0], now))
    return "Expired: a deployment cannot receive it.";
  return null;
}

/**
 * Credentials a deployment can reference: active, one per name, with a name
 * and an expiry the vault will inject. The rest are listed with the reason.
 */
export function referenceableSecrets(credentials = [], now = Date.now()) {
  const byName = new Map();
  for (const credential of credentials) {
    if (credential.status !== "active") continue;
    byName.set(credential.name, [
      ...(byName.get(credential.name) || []),
      credential,
    ]);
  }
  return [...byName.entries()]
    .map(([name, matches]) => {
      const reason = unusableReason(name, matches, now);
      return { name, usable: reason === null, reason };
    })
    .sort((a, b) => (a.name < b.name ? -1 : 1));
}

/**
 * What stops the picked secrets from being sent, or null. A redeploy starts
 * from an earlier revision's names, which may predate the injection rules
 * (vaultNames.js). The vault would refuse such a name (an older EE only when
 * the container starts, after a full build), so the wizard holds the deploy
 * until it is unticked.
 */
export function secretRefsProblem(secretRefs = []) {
  if (secretRefs.length > MAX_SECRETS) return `At most ${MAX_SECRETS} secrets.`;
  const blocked = secretRefs.filter((ref) => injectionNameProblem(ref));
  if (blocked.length === 0) return null;
  return `Untick ${blocked.join(", ")} to continue: a deployment cannot receive ${blocked.length === 1 ? "it" : "them"}.`;
}

export function studioProblem(studio, scaling) {
  if (studio === true && scaling && Number(scaling.minReplicas) < 1) {
    return "Studio is served by replica 0 and requires at least 1 warm replica. Raise min replicas to 1 or turn Studio off.";
  }
  return null;
}

export function settingsProblems({
  base = null,
  name,
  rows,
  variables = [],
  secretRefs,
  studio,
  scaling,
  tracing,
  plan,
  planCap,
  existingMaxReplicas,
}) {
  const typed = envFromRows(rows, secretRefs);
  const problems = typed.problems;
  const own = envFromVariables(variables, {
    keepsEnv: base?.keepsEnv === true,
    rows,
    secretRefs,
  });
  const env = { ...own.env, ...typed.env };
  if (Object.keys(env).length + own.keepEnv.length > MAX_ENV)
    problems.form = `At most ${MAX_ENV} variables.`;
  const nameError = nameProblem(name);
  const secretError = secretRefsProblem(secretRefs);
  const scalingErrors = scaling
    ? scalingProblems(scaling, { plan, planCap, existingMaxReplicas })
    : {};
  const tracingErrors = tracing ? tracingProblems(tracing) : {};
  const studioError = studioProblem(studio, scaling);
  return {
    env,
    keepEnv: own.keepEnv,
    nameError,
    rowProblems: problems,
    variableProblems: own.problems,
    secretError,
    scalingProblems: scalingErrors,
    tracingProblems: tracingErrors,
    studioError,
    ok:
      !nameError &&
      Object.keys(problems).length === 0 &&
      Object.keys(own.problems).length === 0 &&
      !secretError &&
      Object.keys(scalingErrors).length === 0 &&
      Object.keys(tracingErrors).length === 0 &&
      !studioError,
  };
}
