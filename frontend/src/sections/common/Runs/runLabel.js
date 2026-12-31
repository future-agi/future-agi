// Run label `#4B` (D2): experiment ordinal + variant letter. One spelling
// everywhere a run is named (chips, headers, tooltips, pills).
import { withRecordedTarget } from "src/sections/common/RunSettings/targetLinks";
import { runKindOf } from "./runKind";

/** Letter for a 0-based variant index: 0 -> "A", 25 -> "Z", 26 -> "AA". */
export function variantLetter(index) {
  if (!Number.isInteger(index) || index < 0) return "";
  let n = index;
  let out = "";
  do {
    out = String.fromCharCode(65 + (n % 26)) + out;
    n = Math.floor(n / 26) - 1;
  } while (n >= 0);
  return out;
}

/** `#4B` for a canonical Run (uses `label`, else ordinal + letter). */
export function runLabel(run) {
  if (!run) return "";
  if (run.label) return run.label;
  const ord = run.experiment_ordinal ?? run.ordinal;
  if (ord != null && run.letter) return `#${ord}${run.letter}`;
  return run.run_id ? String(run.run_id) : "";
}

/**
 * `{ordinal: 4, letter: "B"}` from `#4B`, or null. W1-1 kept runs: a later
 * run of the config adds `attempt` (`#2A·2` → attempt 2), typed as `#2A·2`,
 * `#2A.2`, `#2A-2` or `#2A 2` because people can't type `·`.
 */
export function parseRunLabel(label) {
  const m = /^#?(\d+)([A-Z]+)(?:\s*[·.-]\s*|\s+)?(\d+)?$/.exec(
    String(label ?? "").trim(),
  );
  if (!m) return null;
  const attempt = m[3] ? Number(m[3]) : null;
  return {
    ordinal: Number(m[1]),
    letter: m[2],
    ...(attempt && attempt > 1 ? { attempt } : {}),
  };
}

/** `#2A`, or `#2A·2` for the second run of the config. */
export function formatRunLabel({ ordinal, letter, attempt } = {}) {
  if (ordinal == null || !letter) return "";
  return `#${ordinal}${letter}${Number(attempt) > 1 ? `·${attempt}` : ""}`;
}

/** A label in a file name or CSV: `2A`, `2A-2`. */
/**
 * W1-1: the base name of a comparison download, every label file-safe
 * (`#2A·2`, `#2B` → `compare-2A-2-2B`; a kept run's `·` never reaches a
 * file name).
 */
export const compareFileBase = (labels = []) =>
  `compare-${(labels ?? []).map((l) => fileSafeLabel(l)).join("-")}`;

export function fileSafeLabel(label) {
  const p = parseRunLabel(label);
  if (!p)
    return String(label ?? "")
      .replace(/^#/, "")
      .replace(/·/g, "-");
  return `${p.ordinal}${p.letter}${p.attempt ? `-${p.attempt}` : ""}`;
}

const norm = (value) =>
  typeof value === "string" ? value.trim().toLowerCase() : "";

const modelNameOf = (run) => {
  const r = withRecordedTarget(run);
  const c = r?.config ?? {};
  return r?.target?.model ?? c.model?.id ?? c.model?.name ?? null;
};

const isGenericRunName = (run, model) => {
  const raw = typeof run?.name === "string" ? run.name.trim() : "";
  if (!raw) return true;
  if (run?.label && norm(raw) === norm(run.label)) return true;
  if (model && norm(raw) === norm(model)) return true;
  return false;
};

/** Short human name: `Support Agent v3`, `Support Reply V4 × gpt-4o-mini`. */
export function runShortName(run) {
  if (!run) return "";
  const r = withRecordedTarget(run);
  const c = r.config ?? {};
  const t = r.target ?? {};
  const model = modelNameOf(r);
  const promptName = c.prompt?.name ?? t.prompt_name;
  const promptVersion = c.prompt?.version ?? t.prompt_version_name;
  const agentName = c.agent?.name ?? t.graph_name;
  const agentVersion = c.agent?.version ?? t.version_name;
  const customName =
    typeof r.name === "string" && r.name.trim() && !isGenericRunName(r, model)
      ? r.name.trim()
      : null;
  if (customName) return customName;
  if (
    (r.target_type === "prompt" ||
      r.task_kind === "prompt" ||
      c.kind === "prompt") &&
    promptName
  )
    return [promptName, promptVersion, model && `× ${model}`]
      .filter(Boolean)
      .join(" ");
  if (
    (r.target_type === "agent" ||
      r.task_kind === "graph" ||
      c.kind === "agent") &&
    agentName
  )
    return [agentName, agentVersion].filter(Boolean).join(" ");
  if (r.name) return r.name;
  if (r.target_type === "external")
    return [t.branch, t.commit].filter(Boolean).join("@") || "External run";
  if (r.target_type === "http" && t.url)
    return `${t.method ?? "POST"} ${t.url}`;
  return r.experiment_name ?? "";
}

/** `#4B Support Agent v3` (label + short name) for menus and tooltips. */
export const runTitle = (run) =>
  [runLabel(run), runShortName(run)].filter(Boolean).join(" ");

/** Index a list of runs by `run_id`. */
export const runsById = (runs) =>
  Object.fromEntries((runs ?? []).filter(Boolean).map((r) => [r.run_id, r]));

const firstPart = (s) =>
  String(s ?? "")
    .split(" · ")[0]
    .split(" × ")[0]
    .trim();

/**
 * IT-R2 G2 P2/P7: the name a person says for a run — what they picked, not
 * the connector or the model (rule 17): `Claude Code`, `Support Agent
 * v3.1`, `Support Ops Reply V1`, `CrewAI support crew`, `Acme voice v2`.
 * The model goes on its own line (`runModelsText`).
 * @param {object} run  canonical Run (with `config` when available)
 * @param {object} [options]
 * @param {boolean} [options.preserveCase=false] keep the extracted name's casing
 */
export function runSpokenName(run, { preserveCase = false } = {}) {
  if (!run) return "";
  const r = withRecordedTarget(run);
  const c = r.config ?? {};
  const t = r.target ?? {};
  const kind =
    c.kind ??
    (r.target_type === "prompt" || r.target_type === "agent"
      ? r.target_type
      : runKindOf(r));
  let raw;
  if (kind === "harness") raw = c.harness?.name ?? t.harness ?? r.name;
  else if (kind === "agent")
    raw = [
      c.agent?.name ?? t.graph_name,
      String(c.agent?.version ?? t.version_name ?? "").replace(
        /\s*\(.*\)$/,
        "",
      ),
    ]
      .filter(Boolean)
      .join(" ");
  else if (kind === "prompt")
    raw = [
      c.prompt?.name ?? t.prompt_name,
      c.prompt?.version ?? t.prompt_version_name,
    ]
      .filter(Boolean)
      .join(" ");
  else raw = r.name;
  const n = firstPart(raw || runShortName(r));
  if (!n || preserveCase) return n;
  return `${n[0].toUpperCase()}${n.slice(1)}`;
}

/** `claude-sonnet-4-5`, `gpt-4.1-mini +1` (every model the run called). */
export function runModelsText(run) {
  const r = withRecordedTarget(run);
  const c = r?.config ?? {};
  const ids = [
    ...new Set(
      [
        ...(Array.isArray(c.models)
          ? c.models.map((m) => m?.id ?? m?.name)
          : []),
        c.model?.id ?? c.model?.name,
        c.voice?.llm?.model,
        r?.target?.model,
      ].filter(Boolean),
    ),
  ];
  if (!ids.length) return "";
  return ids.length > 1 ? `${ids[0]} +${ids.length - 1}` : ids[0];
}

// Real runs carry `experiment_name` and their own `label` (`#3`), but no
// `experiment_ordinal`; only the prototype's runs number their experiment.
// These helpers name the experiment without printing `#undefined`.
const experimentNumberOf = (run) =>
  run?.experiment_ordinal != null && run.experiment_ordinal !== ""
    ? run.experiment_ordinal
    : null;
const experimentNameOf = (run) =>
  typeof run?.experiment_name === "string" ? run.experiment_name.trim() : "";

/** `#4 Ticket triage`, `#4`, `Ticket triage`, or "" when neither is known. */
export function experimentRefOf(run) {
  const number = experimentNumberOf(run);
  return [number != null ? `#${number}` : "", experimentNameOf(run)]
    .filter(Boolean)
    .join(" ");
}

/**
 * The run menu's door to its experiment: `Open experiment #4`, else
 * `Open experiment (Ticket triage)`, else `Open experiment`.
 */
export function openExperimentLabel(run) {
  const number = experimentNumberOf(run);
  if (number != null) return `Open experiment #${number}`;
  const name = experimentNameOf(run);
  return name ? `Open experiment (${name})` : "Open experiment";
}

/**
 * The label a rerun of `run` will get: the next free letter after the
 * experiment's highest one (L7b G3; a kept run, #9A·2, shares its letter and
 * takes none). Null when the experiment number is unknown: the server names
 * the new run, and the dialog then says "a new run".
 */
export function nextRerunLabel(run, siblings = []) {
  const number = experimentNumberOf(run);
  if (number == null) return null;
  const used = (siblings ?? [])
    .filter((r) => r.experiment_id === run.experiment_id)
    .map((r) => r.letter ?? /^#\d+([A-Z])/.exec(r.label ?? "")?.[1])
    .filter(Boolean)
    .map((l) => l.charCodeAt(0) - 65);
  return `#${number}${variantLetter(used.length ? Math.max(...used) + 1 : 0)}`;
}
