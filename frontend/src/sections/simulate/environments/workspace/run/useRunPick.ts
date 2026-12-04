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
};

// More left out than picked, with every key of the suite known: name the picked ones instead.
const shorter = (
  pick: RunPick,
  everyKey: string[] | null | undefined,
): RunPick =>
  pick.all && everyKey && pick.keys.size * 2 > everyKey.length
    ? {
        all: false,
        keys: new Set(everyKey.filter((key) => !pick.keys.has(key))),
      }
    : pick;

/**
 * The run plan's pick of scenarios: the whole suite but some (`all`), or only some. It starts from the scenarios
 * table's pick and reports each change back so the table follows. A new scenario version starts again from all of
 * it, since the server refuses left-out ones it lacks; once its every key is known, the left-out ones it has stay
 * left out. With more left out than picked and every key of the suite known, the
 * picked ones are named instead. Quick ticks settle before the plan and readiness are asked; a split runs whole and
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
}: Options) {
  const [chosen, setChosen] = useState<RunPick | null>(null);
  const tableSig = scenarioIds
    ? `i:${scenarioIds.join("\n")}`
    : `x:${(excludeIds || []).join("\n")}`;
  useEffect(() => setChosen(null), [tableSig]);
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
  const choose = (pick: RunPick) => {
    carried.current = null;
    const next = shorter(pick, everyKey);
    setChosen(next);
    onChange?.(
      next.all ? undefined : [...next.keys],
      next.all ? [...next.keys] : undefined,
    );
  };
  const lastSuite = useRef(suiteId);
  useEffect(() => {
    if (lastSuite.current === suiteId) return;
    const before = lastSuite.current;
    lastSuite.current = suiteId;
    // The first version to arrive is the one the plan opened on, not a new pick.
    if (before != null && current.all && current.keys.size) {
      const left = current.keys;
      choose({ all: true, keys: new Set() });
      carried.current = left;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only a new scenario version resets the pick
  }, [suiteId]);
  useEffect(() => {
    const left = carried.current;
    if (!left || !listSettled) return;
    const kept = everyKey?.filter((key) => left.has(key)) ?? [];
    if (kept.length) choose({ all: true, keys: new Set(kept) });
    else carried.current = null;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once this version's list has loaded
  }, [everyKey, listSettled]);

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
