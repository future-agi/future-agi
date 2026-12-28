import { useMemo } from "react";
import { buildTraceFilterFields } from "./traceFilters";
import { ACTOR_GROUPING, GROUPINGS } from "./traceTable.constants";
import type { Facets } from "./useTraceCalls";

// The Filter panel's fields and the Group by axes the run's facets offer.
export default function useTraceFilterFields({
  facets,
  levelLabels,
  scenarioChips,
}: {
  facets: Facets;
  levelLabels: Record<string, string> | undefined;
  scenarioChips: boolean;
}) {
  // Each facet, not the object: a missing one defaults to a new object per render.
  const { goal, sub_goal, persona, age, attack, task, actor } = facets;
  // Actor sits before Status and No grouping, as in the Filter panel's order.
  const groupings = useMemo(
    () =>
      actor?.length
        ? [...GROUPINGS.slice(0, -2), ACTOR_GROUPING, ...GROUPINGS.slice(-2)]
        : GROUPINGS,
    [actor],
  );
  const filterFields = useMemo(
    () =>
      buildTraceFilterFields(
        { goal, sub_goal, persona, age, attack, task, actor },
        levelLabels,
        { scenarioResult: scenarioChips },
      ),
    [
      scenarioChips,
      goal,
      sub_goal,
      persona,
      age,
      attack,
      task,
      actor,
      levelLabels,
    ],
  );
  return { groupings, filterFields };
}
