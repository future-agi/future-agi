import { useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import { useHarnessScenarios } from "src/api/simulate-environments/scenariosHooks";
import { SCENARIO_PARAM } from "../../helpers/useWorkspaceTab";
import type { ScenarioRow } from "./scenariosStep.types";

// `?scenario=<key>` (Review changes' Open) opens that scenario, wherever the list's page is.
// A review change names the scenario's folder, which is its name, else its key.
export default function useOpenScenarioFromUrl(
  envId: string,
  onOpen: (row: ScenarioRow) => void,
) {
  const [searchParams, setSearchParams] = useSearchParams();
  const openKey = searchParams.get(SCENARIO_PARAM);
  const openLookup = useHarnessScenarios({
    jobId: openKey ? envId : null,
    search: openKey ?? "",
    pageSize: 10,
  });
  useEffect(() => {
    if (!openKey || !openLookup.isFetched || openLookup.isPlaceholderData)
      return;
    const row = openLookup.data?.rows?.find(
      (one) => one.name === openKey || one.scenarioKey === openKey,
    );
    if (row) onOpen(row);
    const next = new URLSearchParams(searchParams);
    next.delete(SCENARIO_PARAM);
    setSearchParams(next, { replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once the lookup for this key answers
  }, [openKey, openLookup.isFetched, openLookup.isPlaceholderData]);
}
