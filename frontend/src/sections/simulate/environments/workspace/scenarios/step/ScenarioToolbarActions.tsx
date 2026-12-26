import { Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import CoverageMatrix from "../CoverageMatrix";
import {
  SCENARIO_TOOLBAR_COMPACT,
  scenarioToolbarButtonSx,
} from "../scenarios.constants";
import type { ScenarioFilterState } from "./useScenarioFilters";

interface ScenarioToolbarActionsProps {
  envId: string;
  versioningEnabled: boolean;
  showSuites: boolean;
  filter: ScenarioFilterState;
  historyOpen: boolean;
  onOpenSuites: () => void;
  onToggleHistory: () => void;
}

// The toolbar's Suites, Coverage and History buttons.
export default function ScenarioToolbarActions({
  envId,
  versioningEnabled,
  showSuites,
  filter,
  historyOpen,
  onOpenSuites,
  onToggleHistory,
}: ScenarioToolbarActionsProps) {
  return (
    <>
      {showSuites && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onOpenSuites}
          startIcon={<Iconify icon="solar:folder-linear" width={13} />}
          sx={{
            ...scenarioToolbarButtonSx,
            [SCENARIO_TOOLBAR_COMPACT]: { px: 0.75 },
          }}
        >
          Suites
        </Button>
      )}
      <CoverageMatrix
        jobId={envId}
        search={filter.query}
        filters={filter.fieldFilters}
        versioned={versioningEnabled}
      />
      {envId && versioningEnabled && (
        <Tooltip arrow title="Scenario history">
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            aria-label="History"
            onClick={onToggleHistory}
            sx={{
              ...scenarioToolbarButtonSx,
              minWidth: 28,
              px: 0,
              ...(historyOpen
                ? {
                    borderColor: "text.primary",
                    bgcolor: "action.selected",
                    color: "text.primary",
                  }
                : { color: "text.secondary" }),
            }}
          >
            <Iconify icon="solar:history-linear" width={14} />
          </Button>
        </Tooltip>
      )}
    </>
  );
}
