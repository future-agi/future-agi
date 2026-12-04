import { useState } from "react";
import {
  Button,
  Divider,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { useRunReliability } from "src/api/simulate-environments/runAnalytics";
import {
  listMatchingCalls,
  uniqueScenarioKeys,
} from "src/api/simulate-environments/rerunScenarios";

interface ReliabilityRow {
  scenario_key?: string;
  verdict?: string;
  failed?: number;
  error?: number;
}

interface ReliabilityData {
  flaky?: number;
  rows?: ReliabilityRow[];
}

export interface RunAgainMenuProps {
  executionId: string;
  canRun: boolean;
  runStarting?: boolean;
  hasTickableCalls?: boolean | null;
  trials?: number;
  scenarioIds?: string[];
  statsFailed?: number;
  onStartRun: (keys: string[] | undefined, trials: number) => void;
}

// Compact "Run again" dropdown on finished non-check runs: puts targeted
// re-runs (failed, flaky) ahead of re-running the entire suite.
export default function RunAgainMenu({
  executionId,
  canRun,
  runStarting = false,
  hasTickableCalls = null,
  trials = 1,
  scenarioIds,
  statsFailed,
  onStartRun,
}: RunAgainMenuProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [resolving, setResolving] = useState(false);

  const { data } = useRunReliability(executionId, {
    enabled: Boolean(executionId),
  });
  const reliability = data as ReliabilityData | undefined;
  const rows =
    reliability && Array.isArray(reliability.rows) ? reliability.rows : null;

  const failedKeys = rows
    ? rows
        .filter((r) => r.verdict === "failed" && r.scenario_key)
        .map((r) => r.scenario_key as string)
    : [];
  const flakyKeys = rows
    ? rows
        .filter((r) => r.verdict === "flaky" && r.scenario_key)
        .map((r) => r.scenario_key as string)
    : [];

  const failedCount = rows
    ? failedKeys.length
    : typeof statsFailed === "number"
      ? statsFailed
      : null;
  const flakyCount = rows
    ? flakyKeys.length
    : typeof reliability?.flaky === "number"
      ? reliability.flaky
      : 0;

  const untickable = hasTickableCalls === false;
  const failedDisabled = untickable || failedCount === 0;
  const flakyDisabled = untickable || flakyCount === 0;

  const failedHint = untickable
    ? "This run can only be re-run in full"
    : failedCount === 0
      ? "No failed scenarios in this run"
      : "Re-run only the scenarios that failed";

  const flakyHint = untickable
    ? "This run can only be re-run in full"
    : flakyCount === 0
      ? trials < 2
        ? "Needs repeat trials to detect flaky scenarios"
        : "No flaky scenarios in this run"
      : "Re-run scenarios with mixed trial results";

  const close = () => setAnchor(null);

  const handleRerunFailed = async () => {
    close();
    if (failedKeys.length > 0) {
      onStartRun(failedKeys, trials);
      return;
    }
    setResolving(true);
    try {
      const calls = await listMatchingCalls(executionId, {
        status: ["failed", "error"],
      });
      const keys = uniqueScenarioKeys(calls);
      if (!keys.length) {
        enqueueSnackbar("No failed scenarios to re-run.", { variant: "info" });
        return;
      }
      onStartRun(keys, trials);
    } catch {
      enqueueSnackbar("Could not read failed scenarios. Try again.", {
        variant: "error",
      });
    } finally {
      setResolving(false);
    }
  };

  const handleRerunFlaky = () => {
    close();
    if (!flakyKeys.length) return;
    onStartRun(flakyKeys, trials);
  };

  const handleRerunAll = () => {
    close();
    onStartRun(scenarioIds?.length ? scenarioIds : undefined, trials);
  };

  const failedLabel =
    failedCount != null && failedCount > 0
      ? `Re-run failed (${failedCount})`
      : "Re-run failed";
  const flakyLabel =
    flakyCount > 0 ? `Re-run flaky (${flakyCount})` : "Re-run flaky";

  return (
    <>
      <Button
        variant="outlined"
        size="small"
        disabled={!canRun || runStarting || resolving}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        startIcon={<Iconify icon="solar:refresh-linear" width={15} />}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={12} />}
        onClick={(e) => setAnchor(e.currentTarget)}
      >
        Run again
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem disabled={failedDisabled} onClick={handleRerunFailed}>
          <ListItemIcon>
            <Iconify icon="solar:close-circle-linear" width={16} />
          </ListItemIcon>
          <ListItemText primary={failedLabel} secondary={failedHint} />
        </MenuItem>
        <MenuItem disabled={flakyDisabled} onClick={handleRerunFlaky}>
          <ListItemIcon>
            <Iconify icon="solar:refresh-circle-linear" width={16} />
          </ListItemIcon>
          <ListItemText primary={flakyLabel} secondary={flakyHint} />
        </MenuItem>
        <Divider />
        <MenuItem onClick={handleRerunAll}>
          <ListItemIcon>
            <Iconify icon="solar:refresh-linear" width={16} />
          </ListItemIcon>
          <ListItemText
            primary="Re-run all"
            secondary="Run every scenario from this run again"
          />
        </MenuItem>
      </Menu>
    </>
  );
}
