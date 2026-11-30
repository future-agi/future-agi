import type { AgentFixRunApi } from "src/generated/api-contracts/api.schemas";

// One environment's epochs on the page, under its header row. `count` is the
// environment's total across every page (the list's environment_counts), so a
// group cut by the pager still says how many it has.
export interface EpochGroup {
  envId: string;
  name: string;
  count: number;
  fixes: AgentFixRunApi[];
}

// Where an epoch's page returns to: this page as it is, filters and all.
export interface EpochsBack {
  path: string;
  search: string;
}

// The page's epochs by environment. The page is newest first, so each group
// keeps that order and the groups follow their newest epoch.
export function groupByEnvironment(
  fixes: AgentFixRunApi[],
  counts: Record<string, number>,
): EpochGroup[] {
  const groups = new Map<string, EpochGroup>();
  fixes.forEach((fix) => {
    const envId = fix.environment_id;
    let group = groups.get(envId);
    if (!group) {
      group = {
        envId,
        name: fix.environment?.name || "Environment",
        count: counts[envId] ?? 0,
        fixes: [],
      };
      groups.set(envId, group);
    }
    group.fixes.push(fix);
  });
  return [...groups.values()].map((group) => ({
    ...group,
    count: Math.max(group.count, group.fixes.length),
  }));
}

export const epochsLabel = (n: number): string =>
  `${n.toLocaleString("en-US")} ${n === 1 ? "epoch" : "epochs"}`;

// The agent version an epoch started from, and for a GitHub agent the branch and
// commit it was built from.
export const versionLabel = (fix: AgentFixRunApi): string | null => {
  const number = fix.agent?.version_number;
  if (number == null) return null;
  return [`v${number}`, fix.agent?.ref].filter(Boolean).join(" · ");
};
