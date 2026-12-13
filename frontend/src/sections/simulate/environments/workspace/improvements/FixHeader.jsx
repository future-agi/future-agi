import PropTypes from "prop-types";
import { useState } from "react";
import { useLocation } from "react-router-dom";
import {
  Box,
  Button,
  FormControlLabel,
  IconButton,
  Link,
  Stack,
  Switch,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { ConfirmDialog } from "src/components/custom-dialog";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  FIX_LIVE_STATES,
  fixErrorOf,
  useStopFixRun,
  useToggleNotifyFixRun,
} from "src/api/simulate-environments/fixRuns";

import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

import EpochMoreMenu from "./EpochMoreMenu";
import FixStatusChip from "./FixStatusChip";
import {
  displayState,
  dispositionLabel,
  epochsBackHref,
  fixName,
  formatCredits,
  identityLine,
  originOf,
  stageLabel,
} from "./fixRunView";

const STOPPABLE = new Set(["queued", "running"]);

// Crumbs stay quiet so the epoch's own name leads the header.
const crumb = { typography: "s1", color: "text.tertiary" };

function CrumbSep() {
  return (
    <Typography
      aria-hidden
      sx={{ typography: "s1", color: "text.disabled", flexShrink: 0 }}
    >
      /
    </Typography>
  );
}

function stopSummary(fix) {
  const n = fix.candidates?.length ?? 0;
  const max = fix.plan?.max_candidates;
  const tried = max
    ? `${n} of up to ${max} candidates`
    : `${n} ${n === 1 ? "candidate" : "candidates"}`;
  return `${tried} ${n === 1 ? "has" : "have"} run · ${formatCredits(fix.spent_credits)} spent so far.`;
}

function StopControl({ fix }) {
  const [asking, setAsking] = useState(false);
  const stop = useStopFixRun(fix.id);
  if (fix.state === "stopping" || stop.isPending) {
    return (
      <Button size="small" variant="outlined" disabled>
        Stopping
      </Button>
    );
  }
  if (!STOPPABLE.has(fix.state)) return null;
  return (
    <>
      <Button
        size="small"
        variant="outlined"
        onClick={() => setAsking(true)}
        startIcon={<Iconify icon="solar:stop-circle-linear" width={16} />}
      >
        Stop
      </Button>
      <ConfirmDialog
        open={asking}
        onClose={() => setAsking(false)}
        title={`Stop ${fixName(fix)}?`}
        content={
          <Stack spacing={1}>
            <Typography sx={{ typography: "s1" }}>
              {stopSummary(fix)}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              Stopping ends the search without picking a candidate. The current
              version stays. The candidates that ran stay on this page; nothing
              more is spent.
            </Typography>
          </Stack>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={() => {
              setAsking(false);
              stop.mutate(undefined, {
                onError: (e) =>
                  enqueueSnackbar(
                    fixErrorOf(e).message || "Could not stop the epoch",
                    { variant: "error" },
                  ),
              });
            }}
          >
            Stop
          </Button>
        }
      />
    </>
  );
}
StopControl.propTypes = { fix: PropTypes.object.isRequired };

function NotifyControl({ fix }) {
  const { canRun } = useSimulationAccess();
  const notify = useToggleNotifyFixRun(fix);
  if (!FIX_LIVE_STATES.has(fix.state)) return null;
  const checked = Boolean(fix.notify_me);
  return (
    <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
      <FormControlLabel
        data-testid="notify-when-done-toggle"
        sx={{ mr: 0, ml: 0 }}
        control={
          <Switch
            size="small"
            checked={checked}
            disabled={!canRun || notify.isPending}
            inputProps={{ "aria-label": "Notify when done" }}
            onChange={(_, next) => {
              notify.mutate(next, {
                onSuccess: (res) =>
                  enqueueSnackbar(
                    res?.notify_me
                      ? "We'll email you when this epoch finishes."
                      : "Completion email turned off.",
                    { variant: "info" },
                  ),
                onError: (e) =>
                  enqueueSnackbar(
                    fixErrorOf(e).message ||
                      "Could not update notification preference",
                    { variant: "error" },
                  ),
              });
            }}
          />
        }
        label={
          <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
            Notify when done
          </Typography>
        }
      />
    </ViewerLock>
  );
}
NotifyControl.propTypes = { fix: PropTypes.object.isRequired };

// Where the origin line links: the Error Feed issue, the earlier epoch (for a re-check),
// or the run the epoch started from.
function originHref(fix, origin, envId, runTestId) {
  if (origin.kind === "issue")
    return paths.dashboard.errorFeed.detail(fix.issue.cluster_id);
  if (origin.kind === "epoch" && origin.epochId)
    return paths.dashboard.simulate.environments.improvement(
      envId,
      origin.epochId,
    );
  if (origin.kind === "run" && runTestId)
    return paths.dashboard.simulate.environments.execution(
      envId,
      runTestId,
      fix.source_run_id,
    );
  return null;
}

// The design's epoch header (ImprovementRunsView): the environment, then the epoch,
// and below it the versions and where it came from, in words. Everything comes from
// the epoch's own read, so a reload or a shared link keeps it.
export default function FixHeader({ fix, runTestId, actions, onOpenLogs }) {
  // The epoch's own environment, so the crumbs and the name it shows agree.
  const envId = fix.environment_id;
  const location = useLocation();
  const { issue } = fix;
  const issueHref = issue
    ? paths.dashboard.errorFeed.detail(issue.cluster_id)
    : null;
  // Back to where the epoch was opened from: the workspace Epochs page, as it was
  // left; else the environment's Epochs tab.
  const openedFrom = epochsBackHref(location.state);
  const epochsHref =
    openedFrom ||
    paths.dashboard.simulate.environments.workspaceTab(envId, "improvements");
  const origin = originOf(fix);
  const originLink = originHref(fix, origin, envId, runTestId);
  const disposition = dispositionLabel(fix);
  const quiet = { typography: "s3", color: "text.subtitle" };
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={2}
      sx={{
        px: 3,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <IconButton
        size="small"
        component={RouterLink}
        href={openedFrom || issueHref || epochsHref}
        aria-label={
          issue && !openedFrom ? "Back to the issue" : "Back to epochs"
        }
      >
        <Iconify
          icon="solar:alt-arrow-left-linear"
          width={18}
          sx={{ color: "text.subtitle" }}
        />
      </IconButton>
      <Box flex={1} minWidth={0}>
        <Stack direction="row" alignItems="center" spacing={0.75}>
          {/* The design's crumbs: the environment, then its Epochs tab. */}
          {fix.environment?.name && (
            <>
              <Typography noWrap sx={{ ...crumb, minWidth: 0 }}>
                <Link
                  component={RouterLink}
                  href={paths.dashboard.simulate.environments.detail(envId)}
                  color="inherit"
                  underline="hover"
                  data-testid="epoch-environment-crumb"
                >
                  {fix.environment.name}
                </Link>
              </Typography>
              <CrumbSep />
            </>
          )}
          <Typography noWrap sx={{ ...crumb, flexShrink: 0 }}>
            <Link
              component={RouterLink}
              href={epochsHref}
              color="inherit"
              underline="hover"
              data-testid="epoch-epochs-crumb"
            >
              Epochs
            </Link>
          </Typography>
          <CrumbSep />
          <Typography
            noWrap
            sx={{ typography: "m2", fontWeight: 600, flexShrink: 0, pr: 0.5 }}
          >
            {fixName(fix)}
          </Typography>
          <FixStatusChip state={displayState(fix)} />
          {disposition && (
            <StatusBadge
              status={fix.closed_as || "neutral"}
              label={disposition}
              size="sm"
              data-testid="epoch-disposition-chip"
            />
          )}
          {/* Queued and Stopping are the status itself; a running epoch says its stage. */}
          {fix.state === "running" && stageLabel(fix) && (
            <Typography
              noWrap
              data-testid="epoch-stage"
              sx={{ typography: "s3", color: "text.tertiary" }}
            >
              {stageLabel(fix)}
            </Typography>
          )}
        </Stack>
        <Typography noWrap sx={quiet}>
          {`${identityLine(fix)} · `}
          {originLink ? (
            <Tooltip arrow describeChild title={origin.label}>
              <Link
                component={RouterLink}
                href={originLink}
                state={{ backTo: location.pathname }}
                color="inherit"
                underline="hover"
                data-testid="epoch-origin"
              >
                {origin.label}
              </Link>
            </Tooltip>
          ) : (
            <Box component="span" data-testid="epoch-origin">
              {origin.label}
            </Box>
          )}
          {(fix.proposer_model || fix.request?.proposer_model) ? (
            <Box component="span" data-testid="epoch-proposer-model">
              {` · Proposer: ${fix.proposer_model || fix.request?.proposer_model}`}
            </Box>
          ) : null}
        </Typography>
      </Box>
      <Stack direction="row" spacing={1} alignItems="center">
        <NotifyControl fix={fix} />
        <StopControl fix={fix} />
        <EpochMoreMenu fix={fix} onOpenLogs={onOpenLogs} />
        {actions}
      </Stack>
    </Stack>
  );
}

FixHeader.propTypes = {
  fix: PropTypes.object.isRequired,
  // The environment's run list id: a run's page needs it.
  runTestId: PropTypes.string,
  actions: PropTypes.node,
  onOpenLogs: PropTypes.func,
};
