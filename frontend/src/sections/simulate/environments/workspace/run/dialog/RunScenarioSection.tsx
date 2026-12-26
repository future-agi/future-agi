import { useMemo } from "react";
import type { HarnessBlockedToolApi } from "src/generated/api-contracts/api.schemas";
import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import { named } from "../../agents/agentVersionStatus";
import RunPlanNote from "../RunPlanNote";
import ScenarioChecklist from "../ScenarioChecklist";
import type { RunScope, Version } from "./runDialog.types";
import type useRunScenarios from "./useRunScenarios";

/** The scenarios to tick, with the ones held back and why; a split runs whole, so its list is locked. */
export default function RunScenarioSection({
  scenarios,
  scope,
  blockedTools,
  runRefused,
  hasUnknownPicks,
  environment,
  areaOf,
  disabled,
  onFixHeld,
}: {
  scenarios: ReturnType<typeof useRunScenarios>;
  scope: RunScope;
  blockedTools: HarnessBlockedToolApi[];
  // The plan says the run would be refused.
  runRefused: boolean;
  // The picked version lacks some of the picks, so the run would send none.
  hasUnknownPicks: boolean;
  environment?: Version;
  // (rowId) → the Ready to run area whose line fixes it, or null.
  areaOf: (rowId: string) => string | null;
  disabled: boolean;
  onFixHeld: (area: string) => void;
}) {
  const { search, setSearch, members, listed, pick } = scenarios;
  const { runAll, runSplit, pickedCount, suiteTotal, selection } = scope;
  const listedTotal = members.data?.pages[0]?.total ?? null;
  // Held back for these versions: picked ones the server reported, by key, with why.
  const heldKeys = useMemo(() => {
    const held = selection?.held_back;
    const byKey: Record<string, string> = held?.by_key ?? {};
    const own: Record<string, string> = held?.reason_by_key ?? {};
    return Object.fromEntries(
      (held?.keys ?? []).map((key) => [
        key,
        own[key] ||
          (COPY.heldCodes as Record<string, string>)[byKey[key]] ||
          selection?.reasons?.[byKey[key]] ||
          "",
      ]),
    );
  }, [selection]);
  const firstHeldArea = Object.values<string>(
    selection?.held_back?.by_key ?? {},
  )
    .map(areaOf)
    .find(Boolean);
  // The last answer stays (dimmed) while ticks are asked about; a pick the version lacks runs none.
  const willRun = () => {
    if (hasUnknownPicks) return 0;
    if (Number.isInteger(selection?.running) && pickedCount !== 0)
      return Math.min(selection?.running ?? 0, pickedCount ?? Infinity);
    return pickedCount;
  };
  const asked = () => {
    if (runSplit) return pickedCount ?? listedTotal;
    return suiteTotal != null && suiteTotal > 0 ? suiteTotal : pickedCount;
  };
  const someTicked = pick.current.keys.size || pick.current.all;
  return (
    <>
      <ScenarioChecklist
        members={listed}
        total={listedTotal}
        picked={willRun()}
        asked={asked()}
        allState={(runAll && "all") || (someTicked ? "some" : "none")}
        query={search}
        onQueryChange={setSearch}
        hasMore={Boolean(members.hasNextPage) && !members.isError}
        loadingMore={members.isFetchingNextPage}
        onLoadMore={() => members.fetchNextPage()}
        loading={members.isLoading}
        isPicked={pick.isPicked}
        heldBack={heldKeys}
        blockedTools={blockedTools}
        runRefused={runRefused}
        envLabel={environment && named(environment)}
        disabled={disabled}
        locked={Boolean(runSplit)}
        onToggle={pick.tick}
        onAll={pick.pickAll}
        onFixHeld={firstHeldArea ? () => onFixHeld(firstHeldArea) : undefined}
      />
      {runSplit && (
        <RunPlanNote data-testid="run-split-picks">
          {COPY.split.locked(runSplit, pick.setAside)}
        </RunPlanNote>
      )}
    </>
  );
}
