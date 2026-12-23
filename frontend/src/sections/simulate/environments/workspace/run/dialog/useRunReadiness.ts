import { useMemo, useState } from "react";
import { useRereadWhenDefaultsMove } from "src/api/simulate-environments/readiness";
import {
  fixIsActive,
  useFixRun,
} from "src/api/simulate-environments/readinessFix";
import type { HarnessCapabilitySelectionReportApi } from "src/generated/api-contracts/api.schemas";
import { readinessView } from "../readiness/readinessView";
import type {
  ReadyView,
  RunEnv,
  RunError,
  RunFix,
  RunPlan,
  RunSelection,
} from "./runDialog.types";
import { useReadiness } from "./runPlanApi";
import type useRunScenarios from "./useRunScenarios";
import type useRunVersions from "./useRunVersions";

/** What readiness holds back for the picked versions and scenarios, and the fix run the server offers for it. */
export default function useRunReadiness({
  env,
  open,
  authored,
  versions,
  scenarios,
  plan,
  trials,
}: {
  env?: RunEnv;
  open?: boolean;
  authored: boolean;
  versions: ReturnType<typeof useRunVersions>;
  scenarios: ReturnType<typeof useRunScenarios>;
  // A sealed release's plan carries the selection itself.
  plan?: RunPlan;
  trials: number;
}) {
  const { runSplit, splitKeys } = scenarios.request;
  const { askKeys, askLeftOut, refused } = scenarios.pick;
  // The Ready to run line Held back's Fix asked for; a new object each ask, so the same line opens again.
  const [focus, setFocus] = useState<{ area: string } | null>(null);
  // What readiness holds back for these picks and scenarios, and how many run; a whole split, its scenarios.
  const selectionKeys = askKeys ?? (runSplit ? splitKeys : null);
  // A selection is asked about only once settled and with at least one picked, else the server refuses the keys.
  const selectionSettled =
    scenarios.splitSettled &&
    (selectionKeys === null || selectionKeys.length > 0);
  const readiness = useReadiness(env?.id, versions.picks, {
    keys: selectionKeys,
    exclude: askLeftOut,
    trials,
    enabled:
      open &&
      authored &&
      versions.versionsReady &&
      selectionSettled &&
      !refused,
    keepPrevious: true,
  });
  const report: HarnessCapabilitySelectionReportApi | undefined =
    readiness.data;
  const reported = env?.composition ? plan?.selection : report?.selection;
  const selection: RunSelection | null | undefined = selectionSettled
    ? reported
    : null;
  const readyView = useMemo<ReadyView | null>(
    () => (report ? readinessView(report) : null),
    [report],
  );
  useRereadWhenDefaultsMove(env?.id, versions.data?.defaults);
  // A held-back row's Fix opens the Ready to run line of its area, when that line is shown.
  const areaOf = useMemo(() => {
    const shown = new Set(readyView?.open.map((line) => line.area));
    const byRow = new Map(
      (report?.areas || []).flatMap((area) =>
        (area.rows || []).map((rowId) => [rowId, area.id] as const),
      ),
    );
    return (rowId: string) => {
      const area = byRow.get(rowId);
      return area && shown.has(area) ? area : null;
    };
  }, [report, readyView]);
  const fixOffered = Boolean(readyView?.groups);
  const fixRun: RunFix | null =
    useFixRun(env?.id, { enabled: open && fixOffered }).data ?? null;
  const failure = readiness.error as RunError | null | undefined;
  const unknownPicks =
    failure?.error === "scenario_selection_unknown"
      ? failure.message ?? null
      : null;
  return {
    readiness,
    readyView,
    selection,
    selectionKeys,
    selectionSettled,
    areaOf,
    focus,
    fixHeld: (area: string) => setFocus({ area }),
    fixOffered,
    fixRun,
    fixActive: fixIsActive(fixRun),
    unknownPicks,
  };
}
