// A new revision of a deployment that already exists: what the form starts
// from, what the person changed in it, and the create request that follows.
//
// EE keeps the replica limits, the tracing setting and the size of a deployment
// when a create leaves them out, but replaces its variables, secret names and
// Studio page with what the create carries. It never shows a variable's value,
// so the page names the variables to keep (`keepEnv`, on an engine whose detail
// says `redeploy.keepEnv`) or asks for their values again (an older engine).

import { observeSettingOf } from "../api/deploymentsApi";
import { liveRevisionOf } from "./format";
import { isHostOnly } from "./reach";
import { hasBriefGap, switchoverOf } from "./switchover";
import {
  DEFAULT_TRACING,
  defaultScalingFor,
  normalizeScaling,
  normalizeTracing,
} from "./scalingTracing";

/**
 * Variables an earlier version of this form added by itself when tracing was
 * on. Nothing reads them, so the page does not ask for their values when the
 * engine cannot keep them.
 */
const ADDED_BY_THIS_FORM = ["FI_TRACING_ENABLED", "FI_SAMPLE_RATE"];

/** The part of a deployment's detail a new revision starts from. */
export function redeployBase(detail) {
  const revision = liveRevisionOf(detail) || (detail.revisions || [])[0] || {};
  return {
    id: detail.id,
    name: detail.name,
    revision: revision.revision,
    revisionCount: detail.revisionCount,
    keepsEnv: detail.redeploy?.keepEnv === true,
    envNames: Object.keys(revision.env || {}),
    envGroups: (revision.envGroupIds || []).length,
    secretRefs: revision.secretRefs || [],
    studio: revision.studio,
    size: revision.size,
    scaling: detail.scaling || detail.scale || null,
    tracing: detail.tracing,
    observe: detail.observe,
    limits: detail.limits,
    replicaFiles: detail.replicaFiles,
    hostOnly: isHostOnly(detail),
    // What callers notice while the new revision takes over.
    switchover: { mode: switchoverOf(detail), briefGap: hasBriefGap(detail) },
  };
}

/** What the person did in the form; everything else follows the deployment. */
export const noEdits = (name = "") => ({
  name,
  rows: [],
  secrets: {},
  variables: { of: null, choices: {} },
  // Only the fields the person changed, and the deployment (its id, null for a
  // new one) they were changed for.
  tracing: { of: null, fields: {} },
});

/** What a person can change about tracing on this page, each by itself. */
const TRACING_FIELDS = ["enabled", "captureContent"];

/**
 * The tracing a new revision starts from. EE's observe view reports the
 * deployment's stored setting (enabled, captureContent and its project name),
 * so the form shows the setting the deployment has.
 */
function tracingFromBase(base) {
  const tracing = normalizeTracing(base.tracing, base.observe);
  const stored = base.observe;
  if (
    typeof base.tracing?.enabled === "boolean" ||
    typeof stored?.enabled !== "boolean"
  ) {
    return tracing;
  }
  return {
    ...tracing,
    enabled: stored.enabled,
    projectName: tracing.projectName || String(stored.projectName || ""),
    ...(typeof stored.captureContent === "boolean"
      ? { captureContent: stored.captureContent }
      : {}),
  };
}

/**
 * The values of an untouched form. `replicaCap` is `replicaCapOf`'s answer;
 * `scaling` is null on a server where scaling is not set up.
 */
function startOf(base, replicaCap) {
  const byDefault = defaultScalingFor(replicaCap);
  if (!base)
    return {
      scaling: byDefault,
      tracing: { ...DEFAULT_TRACING },
      studio: false,
      savedScaling: byDefault,
      // With no limit to go by, the form shows what the server does by itself.
      serverDefault: replicaCap.cap === null,
    };
  const saved =
    base.scaling && !replicaCap.off ? normalizeScaling(base.scaling) : null;
  const scaling = saved || byDefault;
  const studio =
    typeof base.studio === "boolean"
      ? base.studio
      : !scaling || scaling.minReplicas >= 1;
  // Studio runs on replica 0, so a deployment that serves it without a warm
  // replica starts with one: EE refuses the pair (409 studio_unreachable).
  const warm =
    studio && scaling?.minReplicas < 1
      ? {
          ...scaling,
          minReplicas: 1,
          maxReplicas: Math.max(1, scaling.maxReplicas),
        }
      : scaling;
  return {
    scaling: warm,
    tracing: tracingFromBase(base),
    studio,
    // What the deployment has now, or the shown default when it reports none.
    savedScaling: saved || warm,
  };
}

function variablesOf(base, edits) {
  if (!base) return [];
  const choices = edits.variables.of === base.id ? edits.variables.choices : {};
  return base.envNames.map((name) => {
    const leftover = !base.keepsEnv && ADDED_BY_THIS_FORM.includes(name);
    const chosen = Object.hasOwn(choices, name)
      ? choices[name]
      : { choice: leftover ? "remove" : null, value: "" };
    return { name, ...chosen, leftover };
  });
}

/**
 * The person's tracing choices over what the deployment has. Choices made for
 * another deployment do not count here; `tracingLeftOut` says that they would
 * have changed something, so the page can tell.
 */
function tracingOf(edits, start, id) {
  const { of, fields } = edits.tracing;
  const chosen = { ...start.tracing, ...fields };
  if (of === id) return { tracing: chosen, tracingLeftOut: false };
  const leftOut = !same(
    observeSettingOf(chosen),
    observeSettingOf(start.tracing),
  );
  return { tracing: start.tracing, tracingLeftOut: leftOut };
}

/**
 * The form's values: the person's edits over the deployment `base` (or over an
 * empty form when the name is new). A field nobody touched always shows, and
 * sends, what the deployment has. `id` is the deployment the name belongs to,
 * known before its settings are read.
 */
export function formSettings(edits, base, replicaCap, id = base?.id ?? null) {
  const start = startOf(base, replicaCap);
  const picked = new Set(base?.secretRefs);
  for (const [name, on] of Object.entries(edits.secrets)) {
    if (on) picked.add(name);
    else picked.delete(name);
  }
  return {
    id,
    base,
    start,
    name: edits.name,
    rows: edits.rows,
    variables: variablesOf(base, edits),
    secretRefs: [...picked].sort(),
    studio: edits.studio ?? start.studio,
    // Limits typed before the server said that it has no scaling do not count.
    scaling: replicaCap.off ? null : edits.scaling ?? start.scaling,
    ...tracingOf(edits, start, id),
  };
}

/** The tracing fields that differ, over those already changed for `of`. */
function tracingEdits(previous, of, before, after) {
  const fields = previous.of === of ? { ...previous.fields } : {};
  for (const field of TRACING_FIELDS)
    if (after[field] !== before[field]) fields[field] = after[field];
  return { of, fields };
}

/** `next` is `settings` with the fields one control changed; -> new edits. */
export function recordEdits(edits, settings, next) {
  const out = { ...edits, name: next.name, rows: next.rows };
  for (const field of ["studio", "scaling"]) {
    if (next[field] !== settings[field]) out[field] = next[field];
  }
  if (next.tracing !== settings.tracing)
    out.tracing = tracingEdits(
      edits.tracing,
      settings.id,
      settings.tracing,
      next.tracing,
    );
  if (next.secretRefs !== settings.secretRefs) {
    out.secrets = { ...edits.secrets };
    for (const name of settings.secretRefs)
      if (!next.secretRefs.includes(name)) out.secrets[name] = false;
    for (const name of next.secretRefs)
      if (!settings.secretRefs.includes(name)) out.secrets[name] = true;
  }
  if (next.variables !== settings.variables) {
    const of = settings.base?.id ?? null;
    const choices =
      edits.variables.of === of ? { ...edits.variables.choices } : {};
    next.variables.forEach((variable, index) => {
      if (variable !== settings.variables[index])
        choices[variable.name] = {
          choice: variable.choice,
          value: variable.value,
        };
    });
    out.variables = { of, choices };
  }
  return out;
}

const limits = ({ minReplicas, maxReplicas }) => [minReplicas, maxReplicas];
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/** Never true where scaling is not set up: there both sides are null. */
const scalingChanged = ({ scaling, start }) =>
  Boolean(scaling && start.savedScaling) &&
  !same(limits(normalizeScaling(scaling)), limits(start.savedScaling));
const tracingChanged = ({ tracing, start }) =>
  !same(observeSettingOf(tracing), observeSettingOf(start.tracing));

/**
 * `{ from, to }` when a request that sends `scaling` lowers the maximum that
 * the deployment has now, else null: replicas that keep conversations and runs
 * are switched off then. `current` is the deployment as it was read last: the
 * maximum can be another one than when the review opened.
 */
export function loweredMaximum(scaling, current) {
  if (!scaling || !current?.scaling) return null;
  const from = normalizeScaling(current.scaling).maxReplicas;
  const to = scaling.maxReplicas;
  return to < from ? { from, to } : null;
}

/**
 * What the wizard hands to `api.create`, and what "Show as code" shows: one
 * builder for both. For an existing deployment it leaves out what the person
 * did not change and EE keeps by itself, so nothing is overwritten by a value
 * the page only guessed.
 */
export function deployInput({ bundle, settings, checks }) {
  const { base, start, name, secretRefs, studio, scaling, tracing } = settings;
  const input = { name, bundle, env: checks.env, secretRefs, studio };
  if (!base) {
    // The server's own default is left out: one with scaling off refuses the
    // field, and a small one a maximum it cannot give.
    const sends =
      scaling && (!start?.serverDefault || scalingChanged(settings));
    return {
      ...input,
      ...(sends ? { scaling: normalizeScaling(scaling) } : {}),
      ...(tracing ? { observe: observeSettingOf(tracing) } : {}),
    };
  }
  return {
    ...input,
    ...(base.keepsEnv ? { keepEnv: checks.keepEnv } : {}),
    // Only an older engine drops a deployment's size when a create omits it.
    ...(!base.keepsEnv && base.size ? { size: base.size } : {}),
    ...(scalingChanged(settings) ? { scaling: normalizeScaling(scaling) } : {}),
    ...(tracingChanged(settings) ? { observe: observeSettingOf(tracing) } : {}),
  };
}

/** What a redeploy does to each setting, for the review; null when it is new. */
export function redeployChanges(settings, checks) {
  const { base, start } = settings;
  if (!base) return null;
  const sent = Object.keys(checks.env);
  const before = (name) => base.envNames.includes(name);
  const picked = settings.secretRefs;
  return {
    keepsEnv: base.keepsEnv,
    variables: {
      added: sent.filter((name) => !before(name)),
      changed: sent.filter(before),
      kept: checks.keepEnv,
      removed: base.envNames.filter(
        (name) => !sent.includes(name) && !checks.keepEnv.includes(name),
      ),
    },
    secrets: {
      added: picked.filter((name) => !base.secretRefs.includes(name)),
      changed: [],
      kept: picked.filter((name) => base.secretRefs.includes(name)),
      removed: base.secretRefs.filter((name) => !picked.includes(name)),
    },
    scaling: {
      known: Boolean(base.scaling && settings.scaling),
      changed: scalingChanged(settings),
      before: start.savedScaling,
    },
    tracing: {
      known:
        typeof (base.tracing?.enabled ?? base.observe?.enabled) === "boolean",
      changed: tracingChanged(settings),
      before: observeSettingOf(start.tracing),
    },
    studio: { changed: settings.studio !== start.studio },
  };
}
