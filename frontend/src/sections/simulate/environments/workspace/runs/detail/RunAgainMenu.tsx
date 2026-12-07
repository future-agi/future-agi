import { useState, type ReactNode } from "react";
import {
  Button,
  Divider,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useRunReliability } from "src/api/simulate-environments/runAnalytics";
import {
  listMatchingCalls,
  uniqueScenarioKeys,
} from "src/api/simulate-environments/rerunScenarios";

import RetryInterruptedDialog from "./RetryInterruptedDialog";
import { RELIABILITY_VERDICT, RUN_AGAIN_COPY } from "./runAgain.constants";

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

export interface RunResumeSummary {
  resumable: boolean;
  finished?: number | null;
  unfinished?: number | null;
  history?: Array<{ at: string; by?: string | null; calls?: number }>;
}

export interface RunAgainMenuProps {
  executionId: string;
  canRun: boolean;
  runStarting?: boolean;
  hasTickableCalls?: boolean | null;
  trials?: number;
  scenarioIds?: string[];
  statsFailed?: number;
  resume?: RunResumeSummary | null;
  interruptedCount?: number | null;
  notStartedCount?: number | null;
  onReevaluate?: () => void;
  onStartRun?: (keys: string[] | undefined, trials: number) => void;
  onStartRunWithCurrentVersions?: (
    keys: string[] | undefined,
    trials: number,
  ) => void;
}

export default function RunAgainMenu({
  executionId,
  canRun,
  runStarting = false,
  hasTickableCalls = null,
  trials = 1,
  scenarioIds,
  statsFailed,
  resume = null,
  interruptedCount = null,
  notStartedCount = null,
  onReevaluate,
  onStartRun,
  onStartRunWithCurrentVersions,
}: RunAgainMenuProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [resolving, setResolving] = useState(false);
  const [retryDialogOpen, setRetryDialogOpen] = useState(false);

  const { allowed: liveViewAllowed } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );

  const { data } = useRunReliability(executionId, {
    enabled: Boolean(executionId),
  });
  const reliability = data as ReliabilityData | undefined;
  const rows =
    reliability && Array.isArray(reliability.rows) ? reliability.rows : null;

  const failedKeys = rows
    ? rows
        .filter(
          (row) =>
            row.verdict === RELIABILITY_VERDICT.FAILED && row.scenario_key,
        )
        .map((row) => row.scenario_key as string)
    : [];
  const flakyKeys = rows
    ? rows
        .filter(
          (row) =>
            row.verdict === RELIABILITY_VERDICT.FLAKY && row.scenario_key,
        )
        .map((row) => row.scenario_key as string)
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
    ? RUN_AGAIN_COPY.failedHint.untickable
    : failedCount === 0
      ? RUN_AGAIN_COPY.failedHint.none
      : RUN_AGAIN_COPY.failedHint.ready;

  const flakyHint = untickable
    ? RUN_AGAIN_COPY.flakyHint.untickable
    : flakyCount === 0
      ? trials < 2
        ? RUN_AGAIN_COPY.flakyHint.needsTrials
        : RUN_AGAIN_COPY.flakyHint.none
      : RUN_AGAIN_COPY.flakyHint.ready;

  const unfinishedCount =
    resume?.resumable &&
    typeof resume.unfinished === "number" &&
    resume.unfinished > 0
      ? resume.unfinished
      : 0;
  const showRetryInterrupted = liveViewAllowed && unfinishedCount > 0;

  const close = () => setAnchor(null);

  const handleRerunFailed = async () => {
    close();
    if (!onStartRun) return;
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
        enqueueSnackbar(RUN_AGAIN_COPY.noFailedToast, { variant: "info" });
        return;
      }
      onStartRun(keys, trials);
    } catch {
      enqueueSnackbar(RUN_AGAIN_COPY.failedReadErrorToast, {
        variant: "error",
      });
    } finally {
      setResolving(false);
    }
  };

  const handleRerunFlaky = () => {
    close();
    if (!onStartRun || !flakyKeys.length) return;
    onStartRun(flakyKeys, trials);
  };

  const handleReevaluate = () => {
    close();
    onReevaluate?.();
  };

  const handleRerunAll = () => {
    close();
    onStartRun?.(scenarioIds?.length ? scenarioIds : undefined, trials);
  };

  const handleRerunAllCurrentVersions = () => {
    close();
    onStartRunWithCurrentVersions?.(
      scenarioIds?.length ? scenarioIds : undefined,
      trials,
    );
  };

  const handleOpenRetryInterrupted = () => {
    close();
    setRetryDialogOpen(true);
  };

  const failedLabel = RUN_AGAIN_COPY.failedLabel(failedCount);
  const flakyLabel = RUN_AGAIN_COPY.flakyLabel(flakyCount);

  // Build flat menu items without Fragment wrappers so MUI MenuList focus traversal works cleanly.
  const menuItems: ReactNode[] = [];

  if (onStartRun) {
    menuItems.push(
      <MenuItem
        key="rerun-failed"
        disabled={failedDisabled}
        onClick={handleRerunFailed}
      >
        <ListItemIcon>
          <Iconify icon="solar:close-circle-linear" width={16} />
        </ListItemIcon>
        <ListItemText primary={failedLabel} secondary={failedHint} />
      </MenuItem>,
      <MenuItem
        key="rerun-flaky"
        disabled={flakyDisabled}
        onClick={handleRerunFlaky}
      >
        <ListItemIcon>
          <Iconify icon="solar:refresh-circle-linear" width={16} />
        </ListItemIcon>
        <ListItemText primary={flakyLabel} secondary={flakyHint} />
      </MenuItem>,
    );
  }

  if (liveViewAllowed && onReevaluate) {
    if (menuItems.length > 0) {
      menuItems.push(<Divider key="divider-reevaluate" />);
    }
    menuItems.push(
      <MenuItem key="reevaluate" onClick={handleReevaluate}>
        <ListItemIcon>
          <Iconify icon="solar:clipboard-check-linear" width={16} />
        </ListItemIcon>
        <ListItemText
          primary={RUN_AGAIN_COPY.reevaluateLabel}
          secondary={RUN_AGAIN_COPY.reevaluateHint}
        />
      </MenuItem>,
    );
  }

  if (onStartRun) {
    if (menuItems.length > 0) {
      menuItems.push(<Divider key="divider-rerun-all" />);
    }
    if (liveViewAllowed) {
      menuItems.push(
        <MenuItem key="rerun-all-same" onClick={handleRerunAll}>
          <ListItemIcon>
            <Iconify icon="solar:history-linear" width={16} />
          </ListItemIcon>
          <ListItemText
            primary={RUN_AGAIN_COPY.rerunAllSameVersionsLabel}
            secondary={RUN_AGAIN_COPY.rerunAllSameVersionsHint}
          />
        </MenuItem>,
      );
      if (onStartRunWithCurrentVersions) {
        menuItems.push(
          <MenuItem
            key="rerun-all-current"
            onClick={handleRerunAllCurrentVersions}
          >
            <ListItemIcon>
              <Iconify icon="solar:refresh-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              primary={RUN_AGAIN_COPY.rerunAllCurrentVersionsLabel}
              secondary={RUN_AGAIN_COPY.rerunAllCurrentVersionsHint}
            />
          </MenuItem>,
        );
      }
    } else {
      menuItems.push(
        <MenuItem key="rerun-all" onClick={handleRerunAll}>
          <ListItemIcon>
            <Iconify icon="solar:refresh-linear" width={16} />
          </ListItemIcon>
          <ListItemText
            primary={RUN_AGAIN_COPY.rerunAllLabel}
            secondary={RUN_AGAIN_COPY.rerunAllHint}
          />
        </MenuItem>,
      );
    }
  }

  if (showRetryInterrupted) {
    if (menuItems.length > 0) {
      menuItems.push(<Divider key="divider-unfinished" />);
    }
    menuItems.push(
      <ListSubheader
        key="unfinished-header"
        disableSticky
        sx={{
          bgcolor: "transparent",
          typography: "s3",
          fontWeight: 600,
          color: "text.secondary",
          lineHeight: 1.5,
          pt: 0.75,
          pb: 0.25,
        }}
      >
        {RUN_AGAIN_COPY.unfinishedWorkHeader}
      </ListSubheader>,
      <MenuItem key="retry-interrupted" onClick={handleOpenRetryInterrupted}>
        <ListItemIcon>
          <Iconify icon="solar:play-linear" width={16} />
        </ListItemIcon>
        <ListItemText
          primary={RUN_AGAIN_COPY.retryInterruptedLabel(unfinishedCount)}
          secondary={RUN_AGAIN_COPY.retryInterruptedHint}
        />
      </MenuItem>,
    );
  }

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
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        {RUN_AGAIN_COPY.buttonLabel}
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {menuItems}
      </Menu>
      {showRetryInterrupted && (
        <RetryInterruptedDialog
          open={retryDialogOpen}
          executionId={executionId}
          unfinishedCount={unfinishedCount}
          interruptedCount={interruptedCount}
          notStartedCount={notStartedCount}
          onClose={() => setRetryDialogOpen(false)}
        />
      )}
    </>
  );
}
