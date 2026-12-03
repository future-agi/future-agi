import { useEffect, useRef } from "react";
import { resolveScenarioSelection } from "src/api/simulate-environments/scenarioSelection";

const sigOf = (keys) => [...keys].sort().join("\n");
// One pick as a signature: only these keys, or every scenario but these.
const pickSig = (keys, exclude) =>
  keys ? `i:${sigOf(keys)}` : `x:${sigOf(exclude || [])}`;

/**
 * Keeps the scenarios table's selection and the open run plan's list as one pick, matched by scenario key: a tick in
 * either shows in the other. A pick is either only some keys, or every scenario but some (the left-out ones). The
 * table holds row ids, so the plan's keys are found through the list. A key the table doesn't list (another scenario
 * version's) stays picked in the plan only. A plan that opens on everything leaves the table as it is; one that
 * comes back to everything (the last left-out one ticked again) takes the table back to every row too.
 */
export default function usePlanSelectionSync({
  envId,
  selection,
  selectionSig,
  resolveKeys,
  planOpen,
  planKeys,
  planExclude,
  // False while the table is searched or filtered: its "all" is then only the matches, so the plan's all-but pick
  // stays in the plan.
  allButFits = true,
  onPlanKeysChange,
}) {
  // The pick both sides last agreed on, so neither answers its own echo.
  const agreed = useRef(null);
  const planSig = planOpen ? pickSig(planKeys, planExclude) : null;

  // The plan's pick → the table.
  useEffect(() => {
    if (!planOpen) {
      agreed.current = null;
      return undefined;
    }
    if (planSig === null || planSig === agreed.current) return undefined;
    // Opening on everything, with nothing agreed yet: the table keeps its own pick.
    const everything = !planKeys && !planExclude?.length;
    if ((everything && agreed.current === null) || (!planKeys && !allButFits)) {
      agreed.current = planSig;
      return undefined;
    }
    let live = true;
    resolveScenarioSelection(envId, {
      mode: "all",
      pick: (row) => [row.scenario_key, row.id],
    })
      .then((rows) => {
        if (!live) return;
        const wanted = new Set(planKeys || planExclude);
        const shown = rows.filter(([key]) => wanted.has(key));
        const keys = shown.map(([key]) => key);
        agreed.current = planKeys ? pickSig(keys) : pickSig(null, keys);
        if (planKeys) selection.replace(shown.map(([, id]) => id));
        else selection.replaceAll(shown.map(([, id]) => id));
      })
      .catch(() => {});
    return () => {
      live = false;
    };
    // planSig stands for planKeys and planExclude; selection.replace is stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [envId, planOpen, planSig]);

  // The table's pick → the plan, only when the user changes it: the table opening (the Scenarios tab shown while the
  // plan is open) must not wipe the plan's ticks with its empty pick.
  const lastSig = useRef(selectionSig);
  useEffect(() => {
    if (selectionSig === lastSig.current) return undefined;
    lastSig.current = selectionSig;
    if (!planOpen || !onPlanKeysChange) return undefined;
    let live = true;
    resolveKeys()
      .then(({ keys, exclude }) => {
        if (!live) return;
        const picked = keys?.filter(Boolean);
        const sig = pickSig(picked, exclude);
        if (sig === agreed.current) return;
        agreed.current = sig;
        onPlanKeysChange(picked, picked ? undefined : exclude);
      })
      .catch(() => {});
    return () => {
      live = false;
    };
    // Runs on a change of the table's pick only, not on the plan opening.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectionSig]);
}
