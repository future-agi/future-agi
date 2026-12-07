import { useMemo } from "react";
import {
  isSkillTracesEnabled,
  useSkillTracesEnabled,
} from "src/sections/skills/runtime/skillTracesFlag";
import { FILTER_FOR_HAS_EVAL, toBackendFilters } from "./common";
import { hasSkillFilter } from "./skillFilters";

export const SKILL_FILTER_PAUSED =
  "This list is paused because it uses a skill filter and skill traces are off.";

export default function useObserveListScope({ filters, extraFilters, metricFilters, hasEvalFilter }) {
  const skillTracesEnabled = useSkillTracesEnabled();
  const { backendFilters, serialized, requiresSkills } = useMemo(() => {
    const items = toBackendFilters([
      ...filters,
      ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
      ...(extraFilters || []),
      ...(metricFilters || []),
    ]);
    return { backendFilters: items, serialized: JSON.stringify(items), requiresSkills: hasSkillFilter(items) };
  }, [filters, extraFilters, metricFilters, hasEvalFilter]);

  // A retired datasource or cursor continuation can run after a flag change.
  // Check again at dispatch; dropping just the predicate would widen the read.
  const requestParams = (includeSkillLinks = false) => {
    const allowSkills = (requiresSkills || includeSkillLinks) && skillTracesEnabled && isSkillTracesEnabled();
    if (requiresSkills && !allowSkills) {
      throw new DOMException(SKILL_FILTER_PAUSED, "AbortError");
    }
    return {
      filters: serialized,
      ...(includeSkillLinks && allowSkills ? { include_skill_links: true } : {}),
    };
  };

  return { backendFilters, skillTracesEnabled, blocked: requiresSkills && !skillTracesEnabled, requestParams };
}
