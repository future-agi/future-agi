import { useEffect, useRef } from "react";
import { resolveScenarioSelection } from "src/api/simulate-environments/scenarioSelection";

const sigOf = (keys) => [...keys].sort().join("\n");

/**
 * Keeps the scenarios table's selection and the open run plan's list as one pick, matched by scenario key: a tick in
 * either shows in the other. The table holds row ids, so the plan's keys are found through the list. A key the table
 * doesn't list (another scenario version's) stays picked in the plan only. While the plan runs everything its keys
 * are undefined, which leaves the table as it is.
 */
export default function usePlanSelectionSync({
  envId,
  selection,
  selectionSig,
  resolveKeys,
  planOpen,
  planKeys,
  onPlanKeysChange,
}) {
  // The keys both sides last agreed on, so neither answers its own echo.
  const agreed = useRef(null);
  const planSig = planOpen && planKeys ? sigOf(planKeys) : null;

  // The plan's pick → the table.
  useEffect(() => {
    if (!planOpen) {
      agreed.current = null;
      return undefined;
    }
    if (planSig === null || planSig === agreed.current) return undefined;
    let live = true;
    resolveScenarioSelection(envId, {
      mode: "all",
      pick: (row) => [row.scenario_key, row.id],
    })
      .then((rows) => {
        if (!live) return;
        const wanted = new Set(planKeys);
        const shown = rows.filter(([key]) => wanted.has(key));
        agreed.current = sigOf(shown.map(([key]) => key));
        selection.replace(shown.map(([, id]) => id));
      })
      .catch(() => {});
    return () => {
      live = false;
    };
    // planSig stands for planKeys; selection.replace is stable.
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
      .then((keys) => {
        if (!live) return;
        const picked = keys.filter(Boolean);
        const sig = sigOf(picked);
        if (sig === agreed.current) return;
        agreed.current = sig;
        onPlanKeysChange(picked);
      })
      .catch(() => {});
    return () => {
      live = false;
    };
    // Runs on a change of the table's pick only, not on the plan opening.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectionSig]);
}
