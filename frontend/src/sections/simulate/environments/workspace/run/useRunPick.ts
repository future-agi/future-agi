import { useEffect, useMemo, useRef, useState } from "react";
import { useDebounce } from "src/hooks/use-debounce";

// How long the scenario ticks rest before readiness and the plan are asked about them.
export const KEYS_SETTLE_MS = 400;
// The most left-out keys a run plan read sends in its address; past it, the picked ones are the shorter list.
export const MAX_LEFT_OUT = 200;
// The most named keys the server reads for a run plan (RUN_PLAN_MAX_SCENARIOS).
const MAX_NAMED = 1000;

// The whole suite but `keys` (`all`), or only `keys`.
type RunPick = { all: boolean; keys: Set<string> };

type Options = {
  scenarioIds?: string[] | null;
  excludeIds?: string[] | null;
  onChange?: (scenarioIds?: string[], excludeIds?: string[]) => void;
  suiteId?: string | null;
  suiteTotal?: number | null;
  split?: string | null;
  splitKeys?: string[] | null;
  everyKey?: string[] | null;
  // The version's unsearched list has loaded: `everyKey` is known now, or never without paging.
  listSettled?: boolean;
  // The plan is on a scenario version the table doesn't show, so a whole-version pick goes to it by name.
  nameAll?: boolean;
};

// More left out than picked, or a version the table doesn't show, with every key known: name the picked ones.
const shorter = (
  pick: RunPick,
  everyKey: string[] | null | undefined,
  nameAll = false,
): RunPick =>
  pick.all && everyKey && (nameAll || pick.keys.size * 2 > everyKey.length)
    ? {
        all: false,
        keys: new Set(everyKey.filter((key) => !pick.keys.has(key))),
      }
    : pick;

const sigOf = (pick: RunPick) =>
  `${pick.all ? "x" : "i"}:${[...pick.keys].join("\n")}`;

/**
 * The run plan's pick of scenarios: the whole suite but some (`all`), or only some. It starts from the scenarios
 * table's pick and reports each change back so the table follows. A new scenario version starts again from all of
 * it, since the server refuses left-out ones it lacks; once its every key is known, the left-out ones it has stay
 * left out. Going back to the last version with the pick unchanged since brings back its pick. With more left out
 * than picked, or on a version the table doesn't show, and every key known, the picked ones are named instead. Quick ticks settle before the plan and readiness are asked; a split runs whole and
 * names none.
 */
export default function useRunPick({
  scenarioIds,
  excludeIds,
  onChange,
  suiteId,
  suiteTotal,
  split,
  splitKeys,
  everyKey,
  listSettled = false,
  nameAll = false,
}: Options) {
  const [chosen, setChosen] = useState<RunPick | null>(null);
  const tableSig = scenarioIds
    ? `i:${scenarioIds.join("\n")}`
    : `x:${(excludeIds || []).join("\n")}`;
  // The pick on the version before the last switch, kept until the pick changes by hand.
  const back = useRef<{ suiteId: string; pick: RunPick } | null>(null);
  // What the plan last sent the table: the table giving it back keeps the plan's own pick; anything else is a
  // change by hand.
  const sent = useRef<string | null>(null);
  useEffect(() => {
    if (tableSig === sent.current) return;
    back.current = null;
    setChosen(null);
  }, [tableSig]);
  const fromTable = useMemo<RunPick>(
    () =>
      scenarioIds
        ? { all: false, keys: new Set(scenarioIds) }
        : { all: true, keys: new Set(excludeIds || []) },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- tableSig stands for both lists
    [tableSig],
  );
  // A pick from the table takes the shorter list too, once every key is known.
  const current = chosen ?? shorter(fromTable, everyKey);
  // Left out on the last scenario version, until this one's every key is known.
  const carried = useRef<Set<string> | null>(null);
  const choose = (pick: RunPick, byHand = true) => {
    if (byHand) back.current = null;
    carried.current = null;
    const next = shorter(pick, everyKey);
    // The run keeps a whole version whole; only the table gets its scenarios by name.
    const told = shorter(next, everyKey, nameAll);
    const keys = [...told.keys];
    sent.current = sigOf(told);
    setChosen(next);
    onChange?.(told.all ? undefined : keys, told.all ? keys : undefined);
  };
  const lastSuite = useRef(suiteId);
  useEffect(() => {
    if (lastSuite.current === suiteId) return;
    const before = lastSuite.current;
    lastSuite.current = suiteId;
    // The first version to arrive is the one the plan opened on, not a new pick.
    if (before == null) return;
    const prev = back.current;
    back.current = { suiteId: before, pick: current };
    if (prev && prev.suiteId === suiteId) choose(prev.pick, false);
    else if (current.all && current.keys.size) {
      const left = current.keys;
      choose({ all: true, keys: new Set() }, false);
      carried.current = left;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only a new scenario version resets the pick
  }, [suiteId]);
  useEffect(() => {
    if (!listSettled) return;
    const left = carried.current;
    if (left) {
      const kept = new Set(everyKey?.filter((key) => left.has(key)));
      if (kept.size || (nameAll && everyKey))
        choose({ all: true, keys: kept }, false);
      else carried.current = null;
    } else if (
      nameAll &&
      everyKey &&
      current.all &&
      sigOf(shorter(current, everyKey, true)) !== sent.current
    )
      choose(current, false);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once this version's list has loaded
  }, [everyKey, listSettled, nameAll]);

  const runAll = Boolean(split) || (current.all && current.keys.size === 0);
  const runIds = runAll || current.all ? undefined : [...current.keys];
  const leftOut = runAll || !current.all ? undefined : [...current.keys];
  // How many are picked; null until the count is known.
  let pickedCount: number | null | undefined = runIds?.length ?? null;
  if (split) pickedCount = splitKeys?.length ?? null;
  else if (leftOut)
    pickedCount = suiteTotal == null ? null : suiteTotal - leftOut.length;
  else if (runAll) pickedCount = suiteTotal;

  let sig = "*";
  if (runIds) sig = ["i", ...runIds].join("\n");
  else if (leftOut) sig = ["x", ...leftOut].join("\n");
  const settled: string = useDebounce(sig, KEYS_SETTLE_MS);
  const [askKeys, askLeftOut] = useMemo(() => {
    if (split || settled === "*") return [null, null];
    const [kind, ...keys] = settled.split("\n");
    return kind === "i" ? [keys, null] : [null, keys];
  }, [settled, split]);

  return {
    current,
    runAll,
    runIds,
    leftOut,
    pickedCount,
    pending: !split && settled !== sig,
    askKeys,
    askLeftOut,
    setAside: split && !current.all ? current.keys.size : 0,
    tooManyLeftOut: (leftOut?.length ?? 0) > MAX_LEFT_OUT,
    // The server would refuse a plan read of this pick, so none is asked.
    refused:
      (leftOut?.length ?? 0) > MAX_LEFT_OUT ||
      (runIds?.length ?? 0) > MAX_NAMED,
    isPicked: (key: string) =>
      Boolean(split) ||
      (current.all ? !current.keys.has(key) : current.keys.has(key)),
    tick: (key: string) => {
      const keys = new Set(current.keys);
      if (keys.has(key)) keys.delete(key);
      else keys.add(key);
      choose({ all: current.all, keys });
    },
    pickAll: (on: boolean) => choose({ all: on, keys: new Set() }),
  };
}
