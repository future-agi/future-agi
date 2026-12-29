export interface LinkedAgentSummary {
  id: string;
  name: string;
}

export interface ObserveProjectOption {
  id: string;
  name: string;
  linkedAgent?: LinkedAgentSummary | null;
}

export interface RawObserveProject {
  id?: string | number | null;
  name?: string | null;
  linked_agent?: { id?: string | null; name?: string | null } | null;
}

export const OBSERVE_PROJECT_GROUP_CURRENT = "Current project";
export const OBSERVE_PROJECT_GROUP_UNLINKED = "No agent yet";
export const OBSERVE_PROJECT_GROUP_OTHER =
  "Traces another agent — taking one moves it here, and that agent needs a new one";

export function observeProjectGroupRank(
  option: ObserveProjectOption,
  currentAgentId?: string | null,
): number {
  if (!option.linkedAgent) return 1;
  if (currentAgentId && option.linkedAgent.id === currentAgentId) return 0;
  return 2;
}

export function observeProjectGroupLabel(
  option: ObserveProjectOption,
  currentAgentId?: string | null,
): string {
  const rank = observeProjectGroupRank(option, currentAgentId);
  if (rank === 0) return OBSERVE_PROJECT_GROUP_CURRENT;
  if (rank === 1) return OBSERVE_PROJECT_GROUP_UNLINKED;
  return OBSERVE_PROJECT_GROUP_OTHER;
}

/**
 * Map raw Observe project rows into sorted picker options (current agent first,
 * then unlinked projects alphabetically, then projects owned by other agents).
 */
export function mapObserveProjectOptions(
  rows: RawObserveProject[] | undefined,
  currentAgentId?: string | null,
): ObserveProjectOption[] {
  const mapped: ObserveProjectOption[] = (rows ?? [])
    .filter((p) => p?.id != null)
    .map((p) => ({
      id: String(p.id),
      name: String(p.name || p.id),
      linkedAgent:
        p.linked_agent && p.linked_agent.id
          ? {
              id: String(p.linked_agent.id),
              name: String(p.linked_agent.name || "another agent"),
            }
          : null,
    }));

  // MUI Autocomplete requires options to be sorted by group to avoid duplicate group headers.
  return mapped.sort((a, b) => {
    const rankDiff =
      observeProjectGroupRank(a, currentAgentId) -
      observeProjectGroupRank(b, currentAgentId);
    if (rankDiff !== 0) return rankDiff;
    return a.name.localeCompare(b.name);
  });
}

export const MOVE_PROJECT_WARNING =
  "Taking one moves it here, and that agent needs a new one.";
