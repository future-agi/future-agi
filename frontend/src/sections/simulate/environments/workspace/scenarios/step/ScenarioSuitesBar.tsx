import { Button } from "@mui/material";
import { useSnackbar } from "notistack";
import type { NamedSuite } from "src/api/simulate-environments/namedSuites";
import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import GroupsBar from "../GroupsBar";
import { isArchived } from "../scenarios.constants";
import resolveScenarioSelection from "../resolveScenarioSelection";
import type { ScenarioFilterState } from "./useScenarioFilters";
import type { ScenarioSuites } from "./useScenarioSuites";
import type {
  ResolveSelection,
  ScenarioSelection,
  ServedScenarioRow,
  StartRun,
} from "./scenariosStep.types";

interface ScenarioSuitesBarProps {
  envId: string;
  suites: ScenarioSuites;
  filter: ScenarioFilterState;
  sel: ScenarioSelection;
  resolveSelection: ResolveSelection;
  // Every scenario in the environment, and those the search and filters leave.
  totalCount: number;
  matchCount: number;
  readOnly: boolean;
  trials: number;
  onStartRun?: StartRun;
}

const pickLiveSuiteScenarioKey = (row: ServedScenarioRow): string | null => {
  const key = runnableScenarioKey(row);
  if (!key || row?.draft_change === "dropped" || isArchived(row)) {
    return null;
  }
  return key;
};

const isKey = (key: string | null): key is string => Boolean(key);

// The named suites over the table: pick one, save the selection or the search as one, update or run one.
export default function ScenarioSuitesBar({
  envId,
  suites: { namedSuites, createNamedSuite, updateNamedSuite },
  filter: {
    query,
    listFilters,
    hasSearchOrFilters,
    activeSuiteId,
    handleSelectSuite,
  },
  sel,
  resolveSelection,
  totalCount,
  matchCount,
  readOnly,
  trials,
  onStartRun,
}: ScenarioSuitesBarProps) {
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();

  const handleCreateSuiteFromBar = async (suiteName: string) => {
    if (!envId) return;
    let scenarioKeys: string[] = [];
    const fromSelectionOrFilter = sel.count > 0 || hasSearchOrFilters;
    if (sel.count > 0) {
      try {
        scenarioKeys = (
          await resolveSelection(pickLiveSuiteScenarioKey)
        ).filter(isKey);
      } catch {
        enqueueSnackbar("Couldn't read selected scenarios. Try again", {
          variant: "error",
        });
        return;
      }
    } else if (hasSearchOrFilters) {
      try {
        scenarioKeys = (
          await resolveScenarioSelection(envId, {
            search: query,
            filters: listFilters,
            mode: "all",
            pick: pickLiveSuiteScenarioKey,
          })
        ).filter(isKey);
      } catch {
        enqueueSnackbar("Couldn't read matching scenarios. Try again", {
          variant: "error",
        });
        return;
      }
    }
    if (fromSelectionOrFilter && scenarioKeys.length === 0) {
      enqueueSnackbar(
        "Only saved, non-archived scenarios can be added to a suite.",
        { variant: "info" },
      );
      return;
    }
    createNamedSuite.mutate(
      { name: suiteName, scenario_keys: scenarioKeys },
      {
        onSuccess: (created) => {
          sel.clear();
          const addedCount = created.scenario_keys.length;
          enqueueSnackbar(
            `${addedCount} ${addedCount === 1 ? "scenario" : "scenarios"} added to ${created.name}.`,
            {
              variant: "success",
              action: (snackbarKey) => (
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={() => {
                    closeSnackbar(snackbarKey);
                    handleSelectSuite(created.id);
                  }}
                >
                  View suite
                </Button>
              ),
            },
          );
        },
        onError: () =>
          enqueueSnackbar("Couldn't create suite. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const handlePinLatestSuite = (suite: NamedSuite, behindKeys: string[]) => {
    if (!behindKeys.length) return;
    updateNamedSuite.mutate(
      { suiteId: suite.id, pin_latest_keys: behindKeys },
      {
        onSuccess: () =>
          enqueueSnackbar(`Updated ${suite.name} to latest revisions`, {
            variant: "success",
          }),
        onError: () =>
          enqueueSnackbar("Couldn't update suite. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const handleRunSuite = async (suite: NamedSuite) => {
    if (!suite.scenario_keys.length || !onStartRun || !envId) return;
    let runnableKeys: string[];
    try {
      runnableKeys = (
        await resolveScenarioSelection(envId, {
          search: "",
          filters: { named_suite_id: suite.id },
          mode: "all",
          pick: pickLiveSuiteScenarioKey,
        })
      ).filter(isKey);
    } catch {
      enqueueSnackbar("Couldn't start the run. Try again", {
        variant: "error",
      });
      return;
    }
    const suiteKeySet = new Set(suite.scenario_keys);
    const keysToRun = Array.from(
      new Set(runnableKeys.filter((key) => suiteKeySet.has(key))),
    );
    if (!keysToRun.length) {
      enqueueSnackbar(
        `No runnable scenarios in ${suite.name}. Restore archived scenarios or save unsaved drafts first.`,
        { variant: "info" },
      );
      return;
    }
    onStartRun(keysToRun, trials);
  };

  return (
    <GroupsBar
      suites={namedSuites}
      totalCount={totalCount}
      activeSuiteId={activeSuiteId}
      onSelect={handleSelectSuite}
      onCreate={(name) => void handleCreateSuiteFromBar(name)}
      onPinLatest={handlePinLatestSuite}
      onRunSuite={onStartRun ? handleRunSuite : undefined}
      selectedCount={sel.count}
      filteredCount={hasSearchOrFilters ? matchCount : 0}
      readOnly={readOnly}
      creating={createNamedSuite.isPending}
    />
  );
}
