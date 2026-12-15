import { useCallback, useMemo } from "react";
import {
  isSkillTracesEnabled,
  useSkillTracesEnabled,
} from "src/sections/skills/runtime/skillTracesFlag";
import { toBackendFilters, FILTER_FOR_HAS_EVAL } from "./common";
import { isSkillFilterItem } from "./skillFilters";

const SKILL_FILTERS_OFF_MESSAGE =
  "This list has a skill filter and skill traces are off.";

/**
 * What an Observe trace or span list sends as its filters, and whether it may
 * send them at all.
 *
 * While skill traces are off, a list whose filters include a skill filter is
 * `blocked`, and the grid shows a paused state in its place. Reading the list
 * with the other filters only would widen it to traces the skill filter
 * leaves out, so it is not read.
 *
 * `requestParams(includeSkillLinks)` returns the request's `filters` and, when
 * asked for and skill traces are on, `include_skill_links`.
 */
export default function useObserveListScope({
  filters,
  extraFilters,
  metricFilters,
  hasEvalFilter,
}) {
  const skillTracesOn = useSkillTracesEnabled();

  const backendFilters = useMemo(() => {
    const groups = [
      filters,
      hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : null,
      extraFilters,
      metricFilters,
    ];
    return toBackendFilters(groups.flatMap((group) => group || []));
  }, [filters, hasEvalFilter, extraFilters, metricFilters]);

  const filtersParam = useMemo(
    () => JSON.stringify(backendFilters),
    [backendFilters],
  );
  const hasSkillItems = backendFilters.some(isSkillFilterItem);

  const requestParams = useCallback(
    (includeSkillLinks = false) => {
      if (!hasSkillItems && !includeSkillLinks) {
        return { filters: filtersParam };
      }
      // The flag is checked again here, not only at render: AG Grid can still
      // call a datasource it has replaced, or continue a cursor, after the
      // flag turns off.
      const skillsOn = skillTracesOn && isSkillTracesEnabled();
      if (hasSkillItems && !skillsOn) {
        // An AbortError reads as a cancelled request in the grids, so the
        // list shows no error for it.
        throw new DOMException(SKILL_FILTERS_OFF_MESSAGE, "AbortError");
      }
      return includeSkillLinks && skillsOn
        ? { filters: filtersParam, include_skill_links: true }
        : { filters: filtersParam };
    },
    [filtersParam, hasSkillItems, skillTracesOn],
  );

  return {
    backendFilters,
    skillTracesEnabled: skillTracesOn,
    blocked: hasSkillItems && !skillTracesOn,
    requestParams,
  };
}
