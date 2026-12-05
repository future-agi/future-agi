/*
  The environment's real scenarios and pass rules, read into the shapes the RL
  screens use. Two row shapes reach the tab: the scenarios list
  (scenarios.js::scenarioFromApi: scenarioKey, useCase, task, subTasks as the
  raw sub_goal ids, critical, maxTurns, callActors) and the environment
  detail's (harnessDetail.js::toScenarioRow: id is the scenario key, subTasks
  as {id, label}). Both are read here; nothing is invented.
*/
import { normaliseSubTasks } from "src/sections/simulate/environments/workspace/scenarios/scenarioEditor.constants";

import type { RlPassRule, RlScenario } from "./rlTypes";

type Row = Record<string, unknown> & {
  id?: string;
  scenarioKey?: string;
  scenario_key?: string;
  name?: string;
  title?: string;
  useCase?: string;
  task?: string;
  situation?: string;
  persona?: { name?: string; personality?: string } | null;
  subTasks?: unknown[];
  maxTurns?: number | null;
  critical?: boolean;
  lifecycle?: { must_pass?: boolean } | null;
  callActors?: unknown[];
  draftChange?: string | null;
};

// A sub-goal id like "verify_customer" reads as "Verify customer", the way the
// app's own scenario labels show it. A name that is already words is kept.
export const ruleTitle = (name: string) =>
  /^[a-z0-9]+(_[a-z0-9]+)+$/.test(name) ? (name.charAt(0).toUpperCase() + name.slice(1)).replace(/_/g, " ") : name;

const ruleId = (st: unknown) => {
  if (typeof st === "string") return st;
  const o = (st ?? {}) as { id?: string; name?: string };
  return o.id || o.name || "";
};

export function toRlScenario(raw: unknown): RlScenario | null {
  const row = (raw ?? {}) as Row;
  const key = row.scenarioKey || row.scenario_key || row.id;
  if (!key) return null;
  const subTasks = Array.isArray(row.subTasks) ? row.subTasks : [];
  const labels = (normaliseSubTasks(subTasks) as { id: string; label: string }[]).map((s) => ruleTitle(s.label));
  return {
    key: String(key),
    name: String(row.name || row.title || key),
    useCase: String(row.useCase || "Other"),
    instruction: String(row.task || row.situation || ""),
    personaName: row.persona?.name ?? null,
    personality: row.persona?.personality ?? null,
    ruleIds: subTasks.map(ruleId).filter(Boolean),
    ruleLabels: labels,
    maxTurns: row.maxTurns ?? null,
    mustPass: Boolean(row.critical ?? row.lifecycle?.must_pass),
    usesActors: Array.isArray(row.callActors) && row.callActors.length > 0,
    draft: row.draftChange === "added",
    row: raw,
  };
}

export const toRlScenarios = (rows: unknown[] | null | undefined): RlScenario[] =>
  (rows ?? []).map(toRlScenario).filter((s): s is RlScenario => Boolean(s));

const verifierOf = (sg: Record<string, unknown>): RlPassRule["verifier"] => {
  const v = String(sg.verifier ?? sg.settled_by ?? "").toLowerCase();
  if (v === "code" || v === "judge" || v === "code_then_judge") return v;
  if (v === "both") return "code_then_judge";
  const check = Boolean(sg.check);
  const judged = Boolean(sg.judged);
  if (check && judged) return "code_then_judge";
  if (judged) return "judge";
  if (check) return "code";
  return null;
};

// The environment's pass rules: the contract's sub-goal catalogue
// (env.subGoals: name, what, verifier or settled_by/check/judged, subject),
// else the union of the scenarios' own sub-goals.
export function passRulesOf(subGoals: unknown[] | null | undefined, scenarios: RlScenario[]): RlPassRule[] {
  const fromContract = (subGoals ?? [])
    .map((raw) => {
      if (typeof raw === "string") return { id: raw, name: ruleTitle(raw) };
      const sg = (raw ?? {}) as Record<string, unknown>;
      const id = String(sg.id || sg.name || "");
      if (!id) return null;
      return {
        id,
        name: ruleTitle(String(sg.name || id)),
        what: (sg.what as string) ?? null,
        verifier: verifierOf(sg),
        subject: (sg.subject as string) ?? "task",
      } satisfies RlPassRule;
    })
    .filter(Boolean) as RlPassRule[];
  if (fromContract.length) return fromContract;
  const seen = new Map<string, RlPassRule>();
  scenarios.forEach((s) =>
    s.ruleIds.forEach((id, i) => {
      if (!seen.has(id)) seen.set(id, { id, name: s.ruleLabels[i] || ruleTitle(id), verifier: null, subject: "task" });
    }),
  );
  return [...seen.values()];
}

export const isWorkerRule = (r: Pick<RlPassRule, "subject">) => String(r.subject ?? "").startsWith("worker:");
export const workerOf = (r: Pick<RlPassRule, "subject">) => String(r.subject ?? "").replace(/^worker:/, "");
