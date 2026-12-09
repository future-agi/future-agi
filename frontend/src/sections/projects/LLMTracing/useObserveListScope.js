import { useMemo } from "react";
import {
  isSkillTracesEnabled,
  useSkillTracesEnabled,
} from "src/sections/skills/runtime/skillTracesFlag";
import { FILTER_FOR_HAS_EVAL, toBackendFilters } from "./common";
import { hasSkillFilter } from "./skillFilters";

/**
 * The filters an Observe list sends, and whether skill traces allow them.
 *
 * A list with a skill filter is `blocked` while skill traces are off. It is
 * paused rather than read without that filter: dropping only the skill items
 * would widen the read to traces the filter excludes.
 */
export default function useObserveListScope({
  filters,
  extraFilters,
  metricFilters,
  hasEvalFilter,
}) {
  const skillTracesEnabled = useSkillTracesEnabled();
  const { backendFilters, serialized, requiresSkills } = useMemo(() => {
    const items = toBackendFilters([
      ...filters,
      ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
      ...(extraFilters || []),
      ...(metricFilters || []),
    ]);
    return {
      backendFilters: items,
      serialized: JSON.stringify(items),
      requiresSkills: hasSkillFilter(items),
    };
  }, [filters, extraFilters, metricFilters, hasEvalFilter]);

  // A retired datasource or a cursor continuation can still run after the
  // flag changes, so the flag is read again when each request is built.
  const requestParams = (includeSkillLinks = false) => {
    const allowSkills =
      (requiresSkills || includeSkillLinks) &&
      skillTracesEnabled &&
      isSkillTracesEnabled();
    if (requiresSkills && !allowSkills) {
      // The grids treat an AbortError as a cancelled read: no error state.
      throw new DOMException("Skill filters are unavailable.", "AbortError");
    }
    return {
      filters: serialized,
      ...(includeSkillLinks && allowSkills ? { include_skill_links: true } : {}),
    };
  };

  return {
    backendFilters,
    skillTracesEnabled,
    blocked: requiresSkills && !skillTracesEnabled,
    requestParams,
  };
}
