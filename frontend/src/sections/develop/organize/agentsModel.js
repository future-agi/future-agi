// Attach datasets to agents (W9-SCOPE §5 A7): what the Agents dialog shows
// and sends. Agents are Agent Playground graphs, by id. Pure.
import { agentsProblem } from "./orgRules";

/** For each graph: how many of the datasets have it attached. */
export function attachState(datasets, graphId) {
  const n = (datasets ?? []).filter((d) =>
    (d.agent_ids ?? []).includes(graphId),
  ).length;
  if (!n) return "none";
  return n === datasets.length ? "all" : "some";
}

/**
 * Next agent ids per dataset after the user's choices.
 * @param {{id, agent_ids?: string[]}[]} datasets
 * @param {{[graphId: string]: "attach"|"detach"}} choices
 * @returns {{[datasetId: string]: string[]}}
 */
export function nextAgentIds(datasets, choices) {
  const out = {};
  (datasets ?? []).forEach((d) => {
    const set = new Set(d.agent_ids ?? []);
    Object.entries(choices ?? {}).forEach(([g, c]) => {
      if (c === "attach") set.add(g);
      if (c === "detach") set.delete(g);
    });
    out[d.id] = [...set];
  });
  return out;
}

/**
 * The datasets whose agent ids change: their next ids and the ids to
 * `attach` and `detach`. Saves send only those deltas, so a stale row
 * never detaches an agent someone else attached meanwhile.
 */
export function agentChanges(datasets, choices) {
  const next = nextAgentIds(datasets, choices);
  return (datasets ?? [])
    .map((d) => {
      const had = new Set(d.agent_ids ?? []);
      const will = new Set(next[d.id]);
      return {
        ...d,
        next: next[d.id],
        attach: next[d.id].filter((g) => !had.has(g)),
        detach: [...had].filter((g) => !will.has(g)),
      };
    })
    .filter((c) => c.attach.length || c.detach.length);
}

/** The settings body of one change: only the non-empty deltas. */
export const agentPatch = (change) => ({
  ...(change.attach.length ? { attach_agent_ids: change.attach } : {}),
  ...(change.detach.length ? { detach_agent_ids: change.detach } : {}),
});

/**
 * The first problem among the changes (unknown attached agents, the
 * 20-agent limit), or null. Ids the workspace no longer lists are gone on
 * the server too: they neither block a save nor count toward the limit.
 */
export function agentChangesProblem(changes, graphIds) {
  const known = new Set((graphIds ?? []).map(String));
  for (const c of changes ?? []) {
    const p =
      agentsProblem(c.attach, { graphIds }) ??
      agentsProblem(c.next.filter((id) => known.has(String(id))));
    if (p) return p;
  }
  return null;
}

/**
 * Graphs the datasets' own runs targeted that are not attached to all of
 * them (from each item's `suggested_agents`), once each.
 */
export function suggestedGraphs(datasets) {
  const seen = new Map();
  (datasets ?? []).forEach((d) =>
    (d.suggested_agents ?? []).forEach((g) => {
      if (!seen.has(g.id)) seen.set(g.id, g);
    }),
  );
  return [...seen.values()];
}

/**
 * The dialog's opening line. `real`: the real dataset list has no Agent
 * filter, group or latest-run column yet, so it promises none of them.
 */
export const agentsCopy = (n, { real = false } = {}) => {
  if (real)
    return n === 1
      ? "Attach this dataset to the agents it tests."
      : `Attach these ${n} datasets to the agents they test.`;
  return n === 1
    ? "Attach this dataset to the agents it tests. Attached datasets show in the Agent filter and group here, with each agent's latest run on the dataset."
    : `Attach these ${n} datasets to the agents they test. Attached datasets show in the Agent filter and group here, with each agent's latest run on the dataset.`;
};

/** `Support Agent · #4B 86.6%` / `Support Agent · no run yet`. */
export function agentChipText(agent) {
  const r = agent?.last_run;
  if (!r) return `${agent?.name ?? agent?.id} · no run yet`;
  return `${agent.name} · ${r.label}${r.display ? ` ${r.display}` : ""}`;
}

/**
 * `Latest run on Support Agent: #4B (v3), 86.6% Success rate. Baseline #2B
 * 79.4%.` The metric and baseline come from the dataset row.
 */
export function agentTooltip(agent, row) {
  const r = agent?.last_run;
  if (!r) return `No finished run on ${agent?.name ?? "this agent"} yet.`;
  const metric =
    row?.baseline?.metric_name ?? row?.best_run?.metric_name ?? null;
  const head = `Latest run on ${agent.name}: ${r.label}${r.version ? ` (${r.version})` : ""}${
    r.display ? `, ${r.display}${metric ? ` ${metric}` : ""}` : ""
  }.`;
  const b = row?.baseline;
  const base =
    b?.label && b?.display ? ` Baseline ${b.label} ${b.display}.` : "";
  return `${head}${base}`;
}

/** The existing builder link of a graph (RunRowMenu's). */
export const agentBuilderHref = (graphId) =>
  `/dashboard/agents/playground/${graphId}/build`;
