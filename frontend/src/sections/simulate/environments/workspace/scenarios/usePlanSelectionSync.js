import { useEffect, useRef, useState } from "react";
import {
  resolveScenarioSelection,
  runnableScenarioKey,
} from "src/api/simulate-environments/scenarioSelection";

// Quick ticks on either side are synced once, when they stop.
const SETTLE_MS = 300;

const sigOf = (keys) => [...keys].sort().join("\n");
// One pick as a signature: only these keys, or every scenario but these.
const pickSig = (keys, exclude) =>
  keys ? `i:${sigOf(keys)}` : `x:${sigOf(exclude || [])}`;

// Every row of the scenarios table: its id, its key, and the key a run takes (none for a row only the unsaved
// changes add).
export const readTableRows = (envId) =>
  resolveScenarioSelection(envId, {
    mode: "all",
    pick: (row) => ({
      id: row.id,
      key: row.scenario_key,
      runnable: runnableScenarioKey(row),
    }),
  });

/**
 * The table's pick as a run reads it, from every row: the ticked keys, or, with every row picked, every scenario but
 * the unticked ones. `keys: []` when only rows the unsaved changes add are left, since nothing saved would run.
 */
export const pickFromRows = (rows, { mode, idList }) => {
  const marked = new Set(idList);
  if (mode === "all") {
    if (!rows.some((row) => row.runnable && !marked.has(row.id)))
      return { keys: [] };
    return {
      keys: undefined,
      exclude: rows
        .filter((row) => row.runnable && marked.has(row.id))
        .map((row) => row.runnable),
    };
  }
  return {
    keys: rows
      .filter((row) => marked.has(row.id))
      .map((row) => row.runnable)
      .filter(Boolean),
  };
};

// Plan keys the table doesn't list (another scenario version's) stay in the plan whatever the table does.
const keepUnlisted = ({ keys, exclude }, plan, listed) => {
  const extra = (mine, theirs) => [
    ...mine,
    ...(theirs || []).filter((key) => !listed.has(key) && !mine.includes(key)),
  ];
  if (keys) return { keys: plan.keys ? extra(keys, plan.keys) : keys };
  return { exclude: plan.keys ? exclude : extra(exclude, plan.exclude) };
};

/**
 * Keeps the scenarios table's selection and the open run plan's list as one pick, matched by scenario key: a tick in
 * either shows in the other. A pick is either only some keys, or every scenario but some (the left-out ones). The
 * table holds row ids, so its rows are read once while the plan is open and both sides map through them. A key the
 * table doesn't list (another scenario version's) stays in the plan. A plan that opens on everything leaves the
 * table as it is; one that comes back to everything takes the table back to every row too. A pick the table drops on
 * its own (a search, a filter, a finished bulk action) never reaches the plan; the plan's pick goes back to the table.
 * A failed read leaves nothing agreed, so the next change syncs again.
 */
export default function usePlanSelectionSync({
  envId,
  selection,
  selectionSig,
  // True while the table is searched or filtered: its "all" is then only the matches, read with resolveFiltered,
  // and the plan's all-but pick stays in the plan.
  filtered = false,
  resolveFiltered,
  planOpen,
  planKeys,
  planExclude,
  onPlanKeysChange,
}) {
  // The pick both sides last agreed on, so neither answers its own echo.
  const agreed = useRef(null);
  const rows = useRef(null);
  const rowsOf = () => {
    if (!rows.current)
      rows.current = readTableRows(envId).catch((error) => {
        rows.current = null;
        throw error;
      });
    return rows.current;
  };
  const plan = useRef({});
  plan.current = { keys: planKeys, exclude: planExclude };
  const planSig = planOpen ? pickSig(planKeys, planExclude) : null;
  // Bumped when the table's pick changed without the user (a search, a bulk action): the plan's pick goes back to it.
  const [resync, setResync] = useState(0);

  useEffect(() => {
    agreed.current = null;
    rows.current = null;
  }, [envId, planOpen]);

  // The plan's pick → the table.
  useEffect(() => {
    if (planSig === null || planSig === agreed.current) return undefined;
    // Opening on everything, with nothing agreed yet: the table keeps its own pick.
    const everything = !planKeys && !planExclude?.length;
    if (everything && agreed.current === null) {
      agreed.current = planSig;
      return undefined;
    }
    // A searched table's "all" means only the matches: the all-but pick stays in the plan until the search ends.
    if (!planKeys && filtered) return undefined;
    let live = true;
    const timer = setTimeout(() => {
      rowsOf()
        .then((all) => {
          if (!live) return;
          const wanted = new Set(planKeys || planExclude);
          const ids = all
            .filter((row) => wanted.has(row.key))
            .map((row) => row.id);
          agreed.current = planSig;
          if (planKeys) selection.replace(ids);
          else selection.replaceAll(ids);
        })
        .catch(() => {
          if (live) agreed.current = null;
        });
    }, SETTLE_MS);
    return () => {
      live = false;
      clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- planSig stands for planKeys and planExclude; the selection's setters are stable
  }, [envId, planSig, filtered, resync]);

  // The table's pick → the plan, only when the user changes it: the table opening (the Scenarios tab shown while the
  // plan is open) must not wipe the plan's ticks with its empty pick.
  const lastSig = useRef(selectionSig);
  useEffect(() => {
    if (selectionSig === lastSig.current) return undefined;
    lastSig.current = selectionSig;
    if (!planOpen || !onPlanKeysChange) return undefined;
    if (selection.quietRef?.current) {
      agreed.current = null;
      setResync((n) => n + 1);
      return undefined;
    }
    let live = true;
    const timer = setTimeout(async () => {
      try {
        const all = await rowsOf();
        const pick =
          selection.mode === "all" && filtered
            ? { keys: (await resolveFiltered()).filter(Boolean) }
            : pickFromRows(all, selection);
        if (!live) return;
        const listed = new Set(all.map((row) => row.key));
        const { keys, exclude } = keepUnlisted(pick, plan.current, listed);
        const sig = pickSig(keys, exclude);
        if (sig === agreed.current) return;
        agreed.current = sig;
        onPlanKeysChange(keys, keys ? undefined : exclude);
      } catch {
        if (live) agreed.current = null;
      }
    }, SETTLE_MS);
    return () => {
      live = false;
      clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs on a change of the table's pick only, not on the plan opening
  }, [selectionSig]);
}
