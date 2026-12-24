import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Link,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import { DataTable } from "src/components/data-table";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import { paths } from "src/routes/paths";
import {
  FIX_RUNS_PAGE_SIZE,
  fixErrorOf,
  isNotFound,
  useEnvironmentFixRuns,
  useFixLaunchOptions,
  useLaunchFix,
} from "src/api/simulate-environments/fixRuns";
import { isOutsideAttempt } from "src/api/simulate-environments/codingAgent";
import { useVerifyOptions } from "src/api/simulate-environments/verifyChange";

import { versionLabel } from "src/sections/simulate/epochs/epochGroups";

import SideDrawer from "../../components/SideDrawer";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";
import { EpochRowMenu } from "./EpochMoreMenu";
import FixStatusChip from "./FixStatusChip";
import {
  LaunchFixSetup,
  RunEpochButton,
  SetupFooter,
  SetupFrame,
} from "./LaunchFixDialog";
import VerifyChangeDrawer from "./VerifyChangeDrawer";
import { isUncountedAttempt } from "./attemptVerdictView";
import {
  ALL_STATUSES,
  STATUS_OPTIONS,
  displayState,
  dispositionLabel,
  fixName,
  isShipped,
  isStaleForShip,
  listResult,
  originOf,
  winnerOf,
} from "./fixRunView";
import { BUILD_TONES } from "src/api/simulate-environments/_fixtures/buildTones";

const ROW_HEIGHT = 44;
const HEADER_HEIGHT = 40;

const dash = (
  <Typography sx={{ typography: "s3", color: "text.disabled" }}>—</Typography>
);

// Exported for the Epochs page, which lists the same rows across environments.
export function HandOff({ fix }) {
  const winner = winnerOf(fix);
  if (winner?.pull_request_url) {
    return (
      <Link
        href={winner.pull_request_url}
        target="_blank"
        rel="noopener noreferrer"
        onClick={(e) => e.stopPropagation()}
        sx={{ typography: "s2" }}
      >
        Pull request
      </Link>
    );
  }
  if (isShipped(fix, winner)) {
    return <Typography sx={{ typography: "s2" }}>Default</Typography>;
  }
  return dash;
}
HandOff.propTypes = { fix: PropTypes.object.isRequired };

// The agent the epoch changed, and, for an attempt a person's own coding agent made,
// that it came from there. Its verdict is on the Epoch's page. Only a deployment with
// coding-agent attempts on has such an epoch, so the mark needs no setting of its own.
// An attempt that ended before a verdict on its change shares its number with the next
// one, which the platform numbers the same since this one did not count.
const attemptLabel = (fix) => {
  const label = `Attempt ${fix.request.outside_candidate.number} from your coding agent`;
  return isUncountedAttempt(fix) ? `${label}, not counted` : label;
};

function AgentLine({ fix }) {
  const origin = originOf(fix)?.label;
  const text = isOutsideAttempt(fix)
    ? [attemptLabel(fix), origin].filter(Boolean).join(" · ")
    : origin || fix.agent?.name || "";
  return (
    <Typography noWrap sx={{ typography: "s3", color: "text.subtitle" }}>
      {text}
    </Typography>
  );
}
AgentLine.propTypes = { fix: PropTypes.object.isRequired };

export function FixResult({ fix }) {
  const result = listResult(fix);
  if (!result) return dash;
  return (
    <Box minWidth={0}>
      <Typography
        noWrap
        sx={{ typography: "s2", fontVariantNumeric: "tabular-nums" }}
      >
        {result.text}
      </Typography>
      <Typography
        noWrap
        sx={{
          typography: "s3",
          color: result.broke ? BUILD_TONES.red : "text.subtitle",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {result.note}
      </Typography>
    </Box>
  );
}
FixResult.propTypes = { fix: PropTypes.object.isRequired };

export function EpochStatusCell({ fix }) {
  const disposition = dispositionLabel(fix);
  const stale = isStaleForShip(fix);
  const curLabel =
    fix.current_agent_version?.label ||
    (fix.current_agent_version?.version_number != null
      ? `v${fix.current_agent_version.version_number}`
      : "newer");
  return (
    <Stack direction="row" alignItems="center" spacing={0.75} minWidth={0}>
      <FixStatusChip state={displayState(fix)} />
      {fix.state === "queued" && fix.queue?.position != null && (
        <Typography
          noWrap
          data-testid={`epoch-queue-position-${fix.id}`}
          sx={{
            typography: "s3",
            color: "text.subtitle",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {`· #${fix.queue.position}`}
        </Typography>
      )}
      {disposition && (
        <Typography
          noWrap
          data-testid={`epoch-disposition-label-${fix.id}`}
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {`· ${disposition}`}
        </Typography>
      )}
      {stale && (
        <Tooltip
          arrow
          title={`Agent moved on to ${curLabel}. Open this epoch to re-check the change.`}
        >
          <Typography
            noWrap
            data-testid={`epoch-stale-chip-${fix.id}`}
            sx={{
              typography: "s3",
              fontWeight: 500,
              color: "status.warning.fg",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`Stale · ${curLabel}`}
          </Typography>
        </Tooltip>
      )}
    </Stack>
  );
}
EpochStatusCell.propTypes = { fix: PropTypes.object.isRequired };

function compactVersionLabel(full) {
  if (!full) return null;
  // Compact "v3 · main @ 5a19d0e" -> "v3 · 5a19d0e" so the 6-column Env Epochs
  // table keeps the ⋯ actions menu visible beside the builder rail.
  return full.replace(/·\s*[^@]+@\s*/, "· ");
}

const columns = [
  {
    id: "name",
    header: "Name",
    size: 112,
    enableSorting: false,
    cell: ({ row: { original: fix } }) => (
      <Box minWidth={0}>
        <Typography
          noWrap
          sx={{ typography: "s2", fontWeight: 600, color: "text.primary" }}
        >
          {fixName(fix)}
        </Typography>
        <AgentLine fix={fix} />
      </Box>
    ),
  },
  {
    id: "status",
    header: "Status",
    size: 228,
    enableSorting: false,
    cell: ({ row: { original: fix } }) => <EpochStatusCell fix={fix} />,
  },
  {
    id: "version",
    header: "Version",
    size: 105,
    enableSorting: false,
    cell: ({ row: { original: fix } }) => {
      const full = versionLabel(fix);
      const compact = compactVersionLabel(full);
      return compact ? (
        <Tooltip arrow title={full}>
          <Typography
            noWrap
            sx={{ typography: "s2", fontVariantNumeric: "tabular-nums" }}
          >
            {compact}
          </Typography>
        </Tooltip>
      ) : (
        dash
      );
    },
  },
  {
    id: "output",
    header: "Pull request",
    size: 92,
    enableSorting: false,
    cell: ({ row: { original: fix } }) => <HandOff fix={fix} />,
  },
  {
    id: "result",
    header: "Result",
    meta: { flex: 1 },
    minSize: 195,
    enableSorting: false,
    cell: ({ row: { original: fix } }) => <FixResult fix={fix} />,
  },
  {
    id: "actions",
    header: "",
    size: 44,
    enableSorting: false,
    cell: ({ row: { original: fix } }) => <EpochRowMenu fix={fix} />,
  },
];

function formatRunFinishTime(iso) {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatBaselineRunOption(run) {
  const runName = run?.number != null ? `Run ${run.number}` : "Run";
  const finished = formatRunFinishTime(run?.finished_at);
  const failed =
    typeof run?.failed_count === "number" ? `${run.failed_count} failed` : null;
  return [runName, run?.agent_version_label, finished, failed]
    .filter(Boolean)
    .join(" · ");
}

// Launches an Epoch from a chosen finished run (defaulting to the newest) when
// Run Epoch is clicked on the Epochs tab. Only mounted while open so no extra
// query fires on tab render. One drawer throughout: the setup takes over once
// the selected run's launch options have loaded.
function EnvRunEpochDrawer({ envId, onClose }) {
  const { data, isLoading, isError, error, refetch } = useVerifyOptions(
    envId,
    null,
    { enabled: true },
  );
  const baselineRuns = data?.baseline_runs ?? [];
  const [selectedRunId, setSelectedRunId] = useState(null);
  const activeRunId =
    (selectedRunId && baselineRuns.some((r) => r.id === selectedRunId)
      ? selectedRunId
      : baselineRuns[0]?.id) ?? null;
  const setup = useFixLaunchOptions(activeRunId);
  const setupReady = Boolean(activeRunId) && (setup.options || setup.error);
  // Held here: picking another run swaps the form out, and the epoch it started still has to open.
  const launch = useLaunchFix(envId);
  const runPicker =
    baselineRuns.length > 0 ? (
      <TextField
        select
        fullWidth
        size="small"
        label="Source run"
        value={activeRunId ?? ""}
        onChange={(e) => setSelectedRunId(e.target.value)}
        data-testid="env-run-epoch-source-run"
        sx={{
          "& .MuiSelect-select": {
            typography: "s2",
            fontVariantNumeric: "tabular-nums",
          },
        }}
      >
        {baselineRuns.map((run) => (
          <MenuItem
            key={run.id}
            value={run.id}
            sx={{ typography: "s2", fontVariantNumeric: "tabular-nums" }}
          >
            {formatBaselineRunOption(run)}
          </MenuItem>
        ))}
      </TextField>
    ) : null;
  const subtitle =
    baselineRuns.length > 1
      ? "Choose a finished run to start an Epoch from."
      : "Starts from this environment's newest finished run.";
  return (
    <SideDrawer open onClose={onClose} width={640}>
      {setupReady ? (
        <LaunchFixSetup
          open
          envId={envId}
          sourceRunId={activeRunId}
          lead={runPicker}
          launch={launch}
          onClose={onClose}
        />
      ) : (
        <SetupFrame
          titleId="env-run-epoch-title"
          title="Run Epoch"
          subtitle={subtitle}
          footer={
            <SetupFooter onCancel={onClose}>
              <RunEpochButton disabled />
            </SetupFooter>
          }
        >
          {runPicker ? <Box sx={{ mb: 2.5 }}>{runPicker}</Box> : null}
          {isLoading || activeRunId ? (
            <ContentSkeleton variant="rows" rows={3} />
          ) : isError ? (
            <ErrorState
              title="Could not load runs for this environment"
              detail={fixErrorOf(error).message || "Reload and try again."}
              onRetry={() => refetch()}
            />
          ) : (
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              This environment has no finished run yet. Run a simulation first
              to see what fails, then start an Epoch.
            </Typography>
          )}
        </SetupFrame>
      )}
    </SideDrawer>
  );
}
EnvRunEpochDrawer.propTypes = {
  envId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};

export default function ImprovementsPanel({ env }) {
  const navigate = useNavigate();
  const { canRun } = useSimulationAccess();
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(FIX_RUNS_PAGE_SIZE);
  const [status, setStatus] = useState(ALL_STATUSES);
  const [launching, setLaunching] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const filtering = status !== ALL_STATUSES;
  const option = STATUS_OPTIONS.find((o) => o.value === status);
  const { fixes, count, isLoading, error } = useEnvironmentFixRuns(env.id, {
    page,
    pageSize,
    states: option.states,
  });
  // A failed read keeps the last total it knew, so the page stays where it is
  // with its pager and says why it is empty.
  const known = useRef(count);
  if (!error && !isLoading) known.current = count;
  const total = error ? known.current : count;
  // Epochs leave a status as they run, so a poll can shrink the count past
  // this page: the server refuses a page past the end, and the one before it
  // says where the end is now. Until then nothing reads as empty. Any other
  // failure is not a sign of the end.
  const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1);
  const gone = isNotFound(error);
  const pastEnd =
    page > 0 && (gone || (!error && !isLoading && page > lastPage));
  useEffect(() => {
    if (pastEnd) setPage(gone ? page - 1 : lastPage);
  }, [pastEnd, gone, page, lastPage]);
  return (
    // The tab body scrolls as a block; a full-height panel makes the grid
    // scroll inside itself, so the column header stays put and the pager
    // sits under it.
    <Box
      sx={{
        height: "100%",
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        px: 2,
        pb: 2,
      }}
    >
      <ListToolbar>
        <TextField
          select
          size="small"
          value={status}
          onChange={(e) => {
            setStatus(e.target.value);
            setPage(0);
          }}
          SelectProps={{ SelectDisplayProps: { "aria-label": "Status" } }}
          sx={{ minWidth: 180 }}
        >
          {STATUS_OPTIONS.map((o) => (
            <MenuItem key={o.value} value={o.value}>
              {o.label}
            </MenuItem>
          ))}
        </TextField>
        <Box sx={{ flex: 1 }} />
        <Stack direction="row" spacing={1} alignItems="center">
          <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
            <Button
              size="small"
              variant="outlined"
              disabled={!canRun}
              startIcon={<Iconify icon="solar:play-linear" width={14} />}
              onClick={() => setLaunching(true)}
              data-testid="epochs-tab-run-epoch"
            >
              Run Epoch
            </Button>
          </ViewerLock>
          <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
            <Button
              size="small"
              variant="outlined"
              disabled={!canRun}
              startIcon={
                <Iconify icon="solar:check-circle-linear" width={14} />
              }
              onClick={() => setVerifying(true)}
              data-testid="epochs-tab-verify-change"
            >
              Verify a change
            </Button>
          </ViewerLock>
        </Stack>
      </ListToolbar>
      <DataTable
        columns={columns}
        data={fixes}
        isLoading={isLoading || pastEnd}
        rowCount={total}
        getRowId={(fix) => fix.id}
        onRowClick={(fix) =>
          navigate(
            paths.dashboard.simulate.environments.improvement(env.id, fix.id),
          )
        }
        rowHeight={ROW_HEIGHT}
        headerHeight={HEADER_HEIGHT}
        emptyMessage={
          // The list reports its own failures (no global toast).
          error && !gone
            ? "Could not load the epochs. Reload the page to try again."
            : filtering
              ? `No epoch in this environment has the status “${option.label}”. Choose All statuses to see every epoch.`
              : "No epochs have run in this environment yet. To start one, open Debug failures on a finished run and choose Run Epoch."
        }
      />
      {total > 0 && (
        <DataTablePagination
          page={page}
          pageSize={pageSize}
          total={total}
          onPageChange={setPage}
          onPageSizeChange={(size) => {
            setPageSize(size);
            setPage(0);
          }}
        />
      )}
      {launching && (
        <EnvRunEpochDrawer envId={env.id} onClose={() => setLaunching(false)} />
      )}
      {verifying && (
        <VerifyChangeDrawer
          open
          envId={env.id}
          onClose={() => setVerifying(false)}
        />
      )}
    </Box>
  );
}

ImprovementsPanel.propTypes = {
  env: PropTypes.shape({ id: PropTypes.string.isRequired }).isRequired,
};
