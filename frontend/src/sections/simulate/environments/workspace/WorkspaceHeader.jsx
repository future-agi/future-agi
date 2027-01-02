import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Chip,
  Stack,
  Typography,
  Button,
  IconButton,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import CustomTooltip from "src/components/tooltip";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import {
  BENCHMARK_COPY,
  frozenSummaryOf,
  isBenchmarkAwaitingAgent,
} from "../benchmarks/benchmarkCopy";
import { paths } from "src/routes/paths";
import { useDeleteEnvironment } from "src/api/simulate-environments/environments";
import { useEnvironmentVersions } from "src/api/simulate-environments/versions";
import { ENTRY_TAB } from "../environmentOptions";
import {
  DELETE_DIALOG_COPY,
  BUILD_STATUS,
  ENV_STATUS,
} from "../myEnvironments.constants";
import CancelBuildControl from "../buildEnvironment/building/CancelBuildControl";
import LivePill from "./LivePill";
import EnvVersionPin from "./EnvVersionPin";
import useWorkspaceTab from "./helpers/useWorkspaceTab";
import RenameEnvironmentDialog from "./RenameEnvironmentDialog";
import TrialsPicker from "./scenarios/TrialsPicker";
import { compositionSummary } from "./composition/composition.helpers";
import ForkMenu from "./ForkMenu";
import RunSimulationMenu from "./runFromCode/RunSimulationMenu";
import RlTrainingButton from "./rl/RlTrainingButton";
import { WORKSPACE_COPY } from "./workspace.constants";
import useSimulationAccess from "../hooks/useSimulationAccess";
import useDeleteRefusal from "../hooks/useDeleteRefusal";

// The environment workspace header: back to the list, the
// name + status badge + env-version pin, the primary "Run simulation" action, and
// (for a regular, unlocked env) the Fork overflow. Run simulation is the
// product's own navigation — a built env opens its execution detail, otherwise
// the product's run entry. `locked` = template-seeded until forked: the overflow
// is hidden (Fork lives on the Overview card there).
export default function WorkspaceHeader({
  env,
  envState,
  canRun,
  runBlockedReason,
  locked = false,
  allowBuildRename = false,
  backed = false,
  onFork,
  onStartRun,
  onOpenBuildLog,
  buildLogMeta,
  selectionActive = false,
  scenarioCount: serverScenarioCount,
  trialsInPlan = false,
  rlTraining = false,
  rlBlockedReason = null,
  onReviewChanges,
}) {
  const { setTab } = useWorkspaceTab();
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  const [renameOpen, setRenameOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  // Run configuration: the header's Repeats pill sets k, and Run starts a
  // run-all over every scenario × k straight away. A scenario selection on the
  // Scenarios tab takes over the primary Run, so the header yields while one is
  // active. Where runs open the run plan, k is set there instead.
  const [headerTrials, setHeaderTrials] = useState(1);
  const scenarioCount = serverScenarioCount ?? envState?.scenarios?.length ?? 0;
  // Cancel is offered only while the build is actually running (not once it has
  // failed/canceled). CancelBuildControl self-hides otherwise.
  const building =
    env?.buildStatus === BUILD_STATUS.BUILDING &&
    env?.status !== ENV_STATUS.CANCELLING;
  const deleteEnv = useDeleteEnvironment();
  const { showDeleteRefusal, unlockConfirm } = useDeleteRefusal();
  const benchmarkRelease = env?.benchmarkRelease || null;
  const benchmarkLocked = Boolean(benchmarkRelease?.isLocked);
  const unconnectedBenchmark = isBenchmarkAwaitingAgent(env);
  const effectiveCanRun = Boolean(canRun) && !unconnectedBenchmark;
  const effectiveRunBlockedReason = unconnectedBenchmark
    ? BENCHMARK_COPY.connectAgentToRun
    : runBlockedReason;
  const lockedRepeats =
    benchmarkLocked && benchmarkRelease?.repeats > 0
      ? benchmarkRelease.repeats
      : null;
  const effectiveTrials = lockedRepeats ?? headerTrials;
  // Rename (§8) is live for a real backend-backed env. Its response is the §6
  // body, which the mutation writes back into the §6 cache; the workspace
  // overlays that name onto `env`, so the header reflects the new name at once.
  // Gate on `backed` (like Delete) — a forked/template env has no row to PATCH.
  // Locked public benchmarks freeze identity and disable destructive edits.
  const canRename = backed && !benchmarkLocked && (!locked || allowBuildRename);
  // Delete (§2) is live today, but only a real backend-backed env has a row to
  // remove — a forked/template env has none, so it is offered only when backed.
  const canDelete = backed && !locked && !benchmarkLocked;
  const { data: versionsData } = useEnvironmentVersions(env?.id, {
    enabled: Boolean(canDelete && env?.versioning?.enabled && env?.id),
  });
  const hasActiveLock = Boolean(
    versionsData?.lockedVersions?.some((lv) => !lv.unlockedAt),
  );
  const deleteDisabledReason = hasActiveLock
    ? "Unlock all locked versions before deleting this environment."
    : undefined;
  const onDelete = () =>
    deleteEnv.mutate(env.id, {
      onSuccess: () =>
        navigate(
          `${paths.dashboard.simulate.environments.root}?tab=${ENTRY_TAB.MY}`,
        ),
      onError: (error) => showDeleteRefusal(env.id, error),
    });

  return (
    <Stack
      direction={{ xs: "column", md: "row" }}
      alignItems={{ xs: "stretch", md: "center" }}
      justifyContent="space-between"
      useFlexGap
      sx={{
        flexWrap: { xs: "nowrap", md: "wrap" },
        rowGap: 1.5,
        columnGap: 2,
        // The back arrow lines up with the chat rail's icons below it.
        pl: 1,
        pr: { xs: 2, md: 3 },
        py: { xs: 1.5, md: 2 },
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Stack
        direction="row"
        alignItems={{ xs: "flex-start", md: "center" }}
        spacing={{ xs: 1, md: 2 }}
        sx={{ minWidth: 0, flex: { md: "1 1 280px" } }}
      >
        <CustomTooltip show title={WORKSPACE_COPY.back} size="small" arrow>
          <IconButton
            aria-label={WORKSPACE_COPY.back}
            // Back to the environment list on its My Environments tab — the root
            // alone defaults to Build, which dropped you on an empty builder.
            onClick={() =>
              navigate(
                `${paths.dashboard.simulate.environments.root}?tab=${ENTRY_TAB.MY}`,
              )
            }
            sx={{ color: "text.subtitle", flexShrink: 0 }}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={14} />
          </IconButton>
        </CustomTooltip>

        <Box minWidth={0} flex={1}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            useFlexGap
            sx={(theme) => ({
              flexWrap: "wrap",
              [theme.breakpoints.up("md")]: { flexWrap: "nowrap" },
            })}
          >
            {/* Object header: the name is 15/600 (as on every object page), not a 20px page title. */}
            <Typography
              noWrap
              sx={{
                typography: "m1",
                fontWeight: 600,
                minWidth: 0,
                maxWidth: "100%",
              }}
            >
              {env.name}
            </Typography>
            {benchmarkLocked && (
              <CustomTooltip
                show
                title={frozenSummaryOf(benchmarkRelease)}
                size="small"
                arrow
              >
                <span>
                  <StatusBadge
                    status="Locked"
                    label="Locked"
                    role="info"
                    variant="badge"
                    size="sm"
                    dot={false}
                    icon={
                      <Iconify icon="solar:lock-keyhole-linear" width={11} />
                    }
                  />
                </span>
              </CustomTooltip>
            )}
            <LivePill env={env} />
            {canRename && (
              <CustomTooltip
                show
                title={
                  canEdit ? "Rename environment" : WORKSPACE_COPY.viewer.rename
                }
                size="small"
                arrow
              >
                <span>
                  <IconButton
                    aria-label="Rename environment"
                    size="small"
                    disabled={!canEdit}
                    onClick={() => setRenameOpen(true)}
                    sx={{ color: "text.subtitle" }}
                  >
                    <Iconify icon="solar:pen-linear" width={14} />
                  </IconButton>
                </span>
              </CustomTooltip>
            )}
            {/* The default environment version; hidden while versioning is off. */}
            <EnvVersionPin
              env={env}
              onHistory={() => setTab("versions", { kind: "environment" })}
              onReview={onReviewChanges}
            />
          </Stack>
          <Typography noWrap sx={{ typography: "s1", color: "text.subtitle" }}>
            {unconnectedBenchmark
              ? BENCHMARK_COPY.unconnectedSubtitle
              : env.composition
                ? compositionSummary(env.composition)
                : env.tagline}
          </Typography>
        </Box>
      </Stack>

      <Stack
        data-testid="workspace-header-actions"
        direction="row"
        alignItems="center"
        spacing={{ xs: 1, md: 2 }}
        useFlexGap
        sx={{
          flexWrap: "wrap",
          flexShrink: 0,
          justifyContent: { xs: "flex-start", md: "flex-end" },
          pl: { xs: 1, md: 0 },
          "&:empty": { display: "none" },
        }}
      >
        {/* Run controls yield to the in-table selection bar: while a scenario
            selection is active it owns the primary Run, so the header hides its
            Repeats pill + Run to keep one primary action at a time. */}
        {!selectionActive && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            useFlexGap
            sx={{ flexWrap: "wrap" }}
          >
            {effectiveCanRun &&
              (lockedRepeats != null ? (
                <CustomTooltip
                  show
                  arrow
                  size="small"
                  title={`Repeats locked at ${lockedRepeats} by benchmark release`}
                >
                  <span>
                    <Chip
                      size="small"
                      variant="outlined"
                      icon={
                        <Iconify icon="solar:lock-keyhole-linear" width={11} />
                      }
                      label={`${lockedRepeats} repeat${lockedRepeats === 1 ? "" : "s"}`}
                    />
                  </span>
                </CustomTooltip>
              ) : (
                !trialsInPlan && (
                  <TrialsPicker
                    trials={headerTrials}
                    onChange={setHeaderTrials}
                    scenarioCount={scenarioCount}
                    composition={env.composition}
                  />
                )
              ))}
            {rlTraining && (
              <RlTrainingButton
                envId={env.id}
                disabledReason={rlBlockedReason}
              />
            )}
            <RunSimulationMenu
              env={env}
              canRun={effectiveCanRun}
              runBlockedReason={effectiveRunBlockedReason}
              backed={backed && !locked}
              trials={effectiveTrials}
              onRunHere={() => onStartRun?.(undefined, effectiveTrials)}
            />
          </Stack>
        )}

        {/* Cancel build sits to the right of Run simulation while building; it
            self-hides once the build is no longer running. */}
        <CancelBuildControl
          envId={env?.id}
          building={building && !env.adaptationJobId}
          designing={Boolean(env?.beforeDesignApproval)}
          resumable={Boolean(env?.designApproved)}
        />

        {!benchmarkLocked && (
          <ForkMenu
            onFork={locked ? undefined : onFork}
            onDelete={canDelete ? () => setConfirmDelete(true) : undefined}
            deleteDisabledReason={deleteDisabledReason}
            onOpenBuildLog={backed ? onOpenBuildLog : undefined}
            buildLogMeta={buildLogMeta}
          />
        )}
      </Stack>

      {canRename && (
        <RenameEnvironmentDialog
          open={renameOpen}
          env={env}
          onClose={() => setRenameOpen(false)}
        />
      )}

      {canDelete && (
        <ConfirmDialog
          open={confirmDelete}
          onClose={() => setConfirmDelete(false)}
          title={DELETE_DIALOG_COPY.title}
          content={
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              <Box component="span" sx={{ fontWeight: 600 }}>
                {env.name}
              </Box>{" "}
              {DELETE_DIALOG_COPY.body}
            </Typography>
          }
          action={
            <Button
              size="small"
              variant="contained"
              color="error"
              disabled={deleteEnv.isPending}
              onClick={() => {
                setConfirmDelete(false);
                onDelete();
              }}
            >
              {DELETE_DIALOG_COPY.confirm}
            </Button>
          }
        />
      )}
      {unlockConfirm}
    </Stack>
  );
}

WorkspaceHeader.propTypes = {
  onReviewChanges: PropTypes.func,
  env: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    tagline: PropTypes.string,
    surface: PropTypes.string,
    composition: PropTypes.object,
    status: PropTypes.string,
    buildStatus: PropTypes.string,
    adaptationJobId: PropTypes.string,
    beforeDesignApproval: PropTypes.bool,
    designApproved: PropTypes.bool,
    platform: PropTypes.shape({
      runTestId: PropTypes.string,
      testExecutionId: PropTypes.string,
    }),
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    source: PropTypes.shape({ kind: PropTypes.string }),
    benchmarkRelease: PropTypes.shape({
      isLocked: PropTypes.bool,
      releaseId: PropTypes.string,
      upstream: PropTypes.string,
      upstreamRevision: PropTypes.string,
      graderLabel: PropTypes.string,
      repeats: PropTypes.number,
      frozenSummary: PropTypes.string,
    }),
  }).isRequired,
  envState: PropTypes.shape({
    scenarios: PropTypes.arrayOf(PropTypes.any),
  }).isRequired,
  canRun: PropTypes.bool,
  runBlockedReason: PropTypes.string,
  locked: PropTypes.bool,
  allowBuildRename: PropTypes.bool,
  backed: PropTypes.bool,
  onFork: PropTypes.func,
  // Starts a run — (ids, trials); the header run-all passes ids = undefined.
  onStartRun: PropTypes.func,
  onOpenBuildLog: PropTypes.func,
  buildLogMeta: PropTypes.string,
  // True while a scenario selection owns the primary Run; hides the header's.
  selectionActive: PropTypes.bool,
  // Runs open the run plan, whose Trials per scenario sets this, so the header has no picker of its own.
  trialsInPlan: PropTypes.bool,
  scenarioCount: PropTypes.number,
  // Shows wherever rl-access exists (backed, not a template, versioning on); rl-access says what can run.
  rlTraining: PropTypes.bool,
  rlBlockedReason: PropTypes.string,
};
