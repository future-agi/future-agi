import { useMemo, useState } from "react";
import {
  useRunPlan,
  useSuiteMembersPage,
} from "src/api/simulate-environments/versions";
import type { HarnessSuiteMemberApi } from "src/generated/api-contracts/api.schemas";
import useRunPick from "../useRunPick";
import type { RunEnv, ScenarioRequest, Split } from "./runDialog.types";
import type useRunVersions from "./useRunVersions";

/**
 * The scenarios the run asks for: the ones ticked in the picked scenario version's list, or while the picked pair is
 * locked, all of one of its splits.
 */
export default function useRunScenarios({
  env,
  open,
  versions,
  split,
  scenarioIds,
  excludeIds,
  onChange,
}: {
  env?: RunEnv;
  open?: boolean;
  versions: ReturnType<typeof useRunVersions>;
  // The split the user wants; it applies only while the picked pair is locked.
  split: Split | null;
  scenarioIds?: string[];
  excludeIds?: string[];
  onChange?: (scenarioIds?: string[], excludeIds?: string[]) => void;
}) {
  const { versioned, versionsReady, selected, picks, suite, lockedVersion } =
    versions;
  const runSplit = lockedVersion ? split : null;
  const suiteTotal: number | null = suite?.scenarioCount ?? null;
  // A split's scenarios, from its whole-split plan, which readiness reads by name.
  const splitPlan = useRunPlan(env?.id, picks, {
    enabled: open && versionsReady && Boolean(runSplit),
    split: runSplit,
  });
  const splitKeys: string[] | null = runSplit
    ? splitPlan.data?.scenario_keys ?? null
    : null;
  // The list to tick, read a page at a time and searched on the server; a split lists only its own.
  const [search, setSearch] = useState("");
  const searched = search.trim();
  const members = useSuiteMembersPage(env?.id, selected.suite, {
    search: searched,
    split: runSplit,
    picks,
    enabled: open && versioned && Boolean(selected.suite),
  });
  const listed = useMemo<HarnessSuiteMemberApi[] | undefined>(
    () => members.data?.pages.flatMap((page) => page.items || []),
    [members.data],
  );
  // This scenario version's unsearched list has loaded, not the last version's kept on screen.
  const listSettled =
    Boolean(listed) && !members.isPlaceholderData && !searched && !runSplit;
  // Every key of the version, once its whole list has loaded.
  const everyKey =
    listed &&
    listSettled &&
    !members.hasNextPage &&
    listed.length === suiteTotal
      ? listed.map((one) => one.scenario_key)
      : null;
  const pick = useRunPick({
    scenarioIds,
    excludeIds,
    onChange,
    suiteId: selected.suite,
    suiteTotal,
    split: runSplit,
    splitKeys,
    everyKey,
    listSettled,
    nameAll: Boolean(picks.suite),
  });
  const { runAll, runIds, leftOut, pickedCount, tooManyLeftOut } = pick;
  const splitFailed = Boolean(runSplit) && splitPlan.isError;
  const request: ScenarioRequest = {
    runAll,
    runIds,
    leftOut,
    pickedCount,
    tooManyLeftOut,
    runSplit,
    splitKeys,
    lockedVersion,
    suite,
    suiteId: selected.suite,
    suiteTotal,
    // Run-all names no scenarios: the server runs the picked saved suite whole, or its split.
    needsMembers:
      runAll &&
      !runSplit &&
      Boolean(picks.suite || (env?.versioning?.enabled && selected.suite)),
  };
  return {
    request,
    pick,
    search,
    setSearch,
    members,
    listed,
    showsList:
      versioned &&
      Boolean(selected.suite) &&
      // A failed search keeps the list and its search box, so the search can change.
      !(members.isError && !members.data && !searched) &&
      !splitFailed,
    splitPlan,
    splitFailed,
    // A split is asked about once its own scenarios are known; a failed read of them says why on its own.
    splitSettled: !runSplit || Boolean(splitKeys),
  };
}
