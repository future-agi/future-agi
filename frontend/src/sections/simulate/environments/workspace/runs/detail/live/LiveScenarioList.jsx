import PropTypes from "prop-types";
import { useCallback, useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  InputBase,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import EmptyState from "src/sections/simulate/environments/components/EmptyState";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";

import {
  LIVE_SCENARIO_COPY,
  LIVE_SCENARIO_FILTER,
  LIVE_SCENARIO_FILTER_OPTIONS,
  LIVE_SCENARIO_SKELETON_COUNT,
  LIVE_TRIAL_STATE_META,
  LIVE_TRIAL_VERDICT_META,
  countLiveScenarioFilters,
  isNonAgentEndedReason,
  matchesLiveScenarioFilter,
  matchesLiveScenarioSearch,
  resolveLiveTrialVerdict,
} from "./liveScenarioList.constants";
import useLiveTrialSelection from "./useLiveTrialSelection";

function LiveScenarioRow({ trial, isSelected, onSelect }) {
  const stateMeta =
    LIVE_TRIAL_STATE_META[trial.state] ??
    LIVE_TRIAL_STATE_META[LIVE_TRIAL_STATE.QUEUED];
  const verdict = resolveLiveTrialVerdict(trial);
  const verdictMeta = verdict ? LIVE_TRIAL_VERDICT_META[verdict] : null;
  const endedReasonText = trial.ended_reason?.text?.trim() || null;
  const nonAgentReason = isNonAgentEndedReason(trial.ended_reason);

  const metadataParts = [
    trial.persona_label,
    trial.trial_index != null
      ? LIVE_SCENARIO_COPY.trialIndexLabel(trial.trial_index)
      : null,
    trial.turn_count > 0
      ? LIVE_SCENARIO_COPY.turnCountLabel(trial.turn_count)
      : null,
  ].filter(Boolean);

  const endedReasonBlock = endedReasonText ? (
    <Box
      data-testid="trial-ended-reason-container"
      data-ended-reason-domain={trial.ended_reason?.domain ?? ""}
      data-non-agent-reason={nonAgentReason ? "true" : "false"}
      sx={{
        mt: 0.75,
        px: 1,
        py: 0.625,
        borderRadius: 0.75,
        bgcolor: nonAgentReason ? "background.neutral" : "status.danger.bg",
        border: "1px solid",
        borderColor: nonAgentReason ? "divider" : "status.danger.border",
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={0.625}>
        <Iconify
          icon={
            nonAgentReason
              ? "solar:info-circle-linear"
              : "solar:danger-circle-linear"
          }
          width={14}
          sx={{
            color: nonAgentReason ? "text.secondary" : "status.danger.fg",
            flexShrink: 0,
            mt: 0.125,
          }}
        />
        <Typography
          component="span"
          data-testid="trial-ended-reason"
          sx={{
            typography: "s3",
            color: nonAgentReason ? "text.secondary" : "status.danger.fg",
            wordBreak: "break-word",
          }}
        >
          {endedReasonText}
        </Typography>
      </Stack>
    </Box>
  ) : null;

  return (
    <Box
      role="listitem"
      sx={{
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Box
        component="button"
        type="button"
        onClick={() => onSelect(trial)}
        aria-current={isSelected ? "true" : undefined}
        data-testid={`live-scenario-row-${trial.call_execution_id}`}
        data-trial-state={trial.state}
        data-trial-verdict={verdict ?? ""}
        sx={{
          display: "block",
          width: "100%",
          textAlign: "left",
          border: 0,
          m: 0,
          px: 2,
          py: 1.25,
          position: "relative",
          cursor: "pointer",
          font: "inherit",
          bgcolor: isSelected ? "action.selected" : "transparent",
          transition: "background-color 120ms",
          "&:hover": {
            bgcolor: isSelected ? "action.selected" : "action.hover",
          },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: -2,
          },
        }}
      >
        {isSelected && (
          <Box
            aria-hidden="true"
            sx={{
              position: "absolute",
              left: 0,
              top: 0,
              bottom: 0,
              width: 3,
              bgcolor:
                trial.state === LIVE_TRIAL_STATE.RUNNING
                  ? "status.info.solid"
                  : "text.primary",
            }}
          />
        )}

        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={0.75}
        >
          <Typography
            component="span"
            noWrap
            sx={{
              typography: "s1",
              fontWeight: isSelected ? 600 : 500,
              color: "text.primary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {trial.scenario_name}
          </Typography>
          {trial.critical && (
            <Tooltip arrow title={LIVE_SCENARIO_COPY.criticalTooltip}>
              <Box
                component="span"
                data-testid="trial-critical-marker"
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.375,
                  px: 0.625,
                  py: 0.125,
                  borderRadius: 0.5,
                  bgcolor: "status.warning.bg",
                  color: "status.warning.fg",
                  flexShrink: 0,
                }}
              >
                <Iconify icon="solar:danger-triangle-linear" width={12} />
                <Typography
                  component="span"
                  sx={{ typography: "s3", fontWeight: 500, color: "inherit" }}
                >
                  {LIVE_SCENARIO_COPY.criticalLabel}
                </Typography>
              </Box>
            </Tooltip>
          )}
        </Stack>

        {metadataParts.length > 0 && (
          <Typography
            component="div"
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
          >
            {metadataParts.join(" · ")}
          </Typography>
        )}

        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{ mt: 0.75 }}
        >
          <Box
            component="span"
            data-testid="trial-execution-state"
            sx={{ display: "inline-flex", alignItems: "center", minWidth: 0 }}
          >
            <StatusBadge
              status={stateMeta.statusKey}
              label={stateMeta.label}
              role={stateMeta.role}
              variant="dot"
              size="sm"
            />
          </Box>
          {verdictMeta && (
            <Box
              component="span"
              data-testid="trial-verdict"
              sx={{
                display: "inline-flex",
                alignItems: "center",
                flexShrink: 0,
              }}
            >
              <StatusBadge
                status={verdictMeta.statusKey}
                label={verdictMeta.label}
                role={verdictMeta.role}
                variant="badge"
                size="sm"
              />
            </Box>
          )}
        </Stack>

        {endedReasonBlock &&
          (nonAgentReason ? (
            <Tooltip arrow title={LIVE_SCENARIO_COPY.nonAgentReasonTooltip}>
              {endedReasonBlock}
            </Tooltip>
          ) : (
            endedReasonBlock
          ))}
      </Box>
    </Box>
  );
}

LiveScenarioRow.propTypes = {
  trial: PropTypes.shape({
    call_execution_id: PropTypes.string.isRequired,
    scenario_key: PropTypes.string,
    scenario_name: PropTypes.string.isRequired,
    persona_label: PropTypes.string,
    trial_index: PropTypes.number,
    critical: PropTypes.bool,
    state: PropTypes.string.isRequired,
    verdict: PropTypes.string,
    ended_reason: PropTypes.shape({
      code: PropTypes.string,
      domain: PropTypes.string,
      text: PropTypes.string,
    }),
    turn_count: PropTypes.number,
  }).isRequired,
  isSelected: PropTypes.bool.isRequired,
  onSelect: PropTypes.func.isRequired,
};

function LoadingRows() {
  return (
    <Stack
      data-testid="live-scenario-list-loading"
      divider={
        <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
      }
    >
      {Array.from({ length: LIVE_SCENARIO_SKELETON_COUNT }, (_, index) => (
        <Box key={index} sx={{ px: 2, py: 1.5 }}>
          <Skeleton variant="text" width="72%" height={18} />
          <Skeleton variant="text" width="54%" height={14} sx={{ mt: 0.25 }} />
          <Stack
            direction="row"
            justifyContent="space-between"
            sx={{ mt: 0.75 }}
          >
            <Skeleton variant="rounded" width={64} height={16} />
            <Skeleton variant="rounded" width={54} height={18} />
          </Stack>
        </Box>
      ))}
    </Stack>
  );
}

/**
 * Left-column live scenario list for an active simulation run.
 * Keeps execution state strictly separated from verdict, displays plain-English
 * ended-reason text for non-agent/infra failures, supports filter pills +
 * search, and wires URL `?trial=` selection with auto-follow and a
 * "Back to the running call" return control.
 */
export default function LiveScenarioList({
  trials = [],
  totalCount,
  selectedTrialId,
  onSelectTrial,
  onReturnToRunning,
  isPinned,
  isFollowing,
  runningTrial,
  canReturnToRunning,
  loading = false,
  sx,
}) {
  const isControlled = selectedTrialId !== undefined;
  const internalSelection = useLiveTrialSelection({
    trials,
    syncUrl: !isControlled,
  });

  const [activeFilter, setActiveFilter] = useState(LIVE_SCENARIO_FILTER.ALL);
  const [searchQuery, setSearchQuery] = useState("");

  const activeSelectedTrialId = isControlled
    ? selectedTrialId
    : internalSelection.selectedTrialId;
  const activeRunningTrial =
    runningTrial !== undefined ? runningTrial : internalSelection.runningTrial;

  const activeSelectedTrial = useMemo(
    () =>
      trials.find(
        (trial) => trial.call_execution_id === activeSelectedTrialId,
      ) ?? null,
    [trials, activeSelectedTrialId],
  );

  const activeIsPinned =
    isPinned !== undefined ? isPinned : internalSelection.isPinned;

  const activeIsFollowing =
    isFollowing !== undefined
      ? isFollowing
      : Boolean(
          !activeIsPinned &&
            activeSelectedTrial &&
            (activeSelectedTrial.state === LIVE_TRIAL_STATE.RUNNING ||
              activeSelectedTrial.state === LIVE_TRIAL_STATE.GRADING),
        );

  const activeCanReturnToRunning =
    canReturnToRunning !== undefined
      ? canReturnToRunning
      : Boolean(
          activeRunningTrial &&
            activeSelectedTrial &&
            activeSelectedTrial.state !== LIVE_TRIAL_STATE.RUNNING &&
            activeSelectedTrial.call_execution_id !==
              activeRunningTrial.call_execution_id &&
            (isControlled ? Boolean(onReturnToRunning) : activeIsPinned),
        );

  const searchMatchedTrials = useMemo(
    () =>
      trials.filter((trial) => matchesLiveScenarioSearch(trial, searchQuery)),
    [trials, searchQuery],
  );

  const filterCounts = useMemo(
    () => countLiveScenarioFilters(searchMatchedTrials),
    [searchMatchedTrials],
  );

  const visibleTrials = useMemo(
    () =>
      searchMatchedTrials.filter((trial) =>
        matchesLiveScenarioFilter(trial, activeFilter),
      ),
    [searchMatchedTrials, activeFilter],
  );

  const handleSelectTrial = useCallback(
    (trial) => {
      if (!isControlled) {
        internalSelection.selectTrial(trial.call_execution_id);
      }
      if (onSelectTrial) {
        onSelectTrial(trial.call_execution_id, trial);
      }
    },
    [internalSelection, isControlled, onSelectTrial],
  );

  const handleReturnToRunning = useCallback(() => {
    if (
      activeRunningTrial &&
      (!matchesLiveScenarioFilter(activeRunningTrial, activeFilter) ||
        !matchesLiveScenarioSearch(activeRunningTrial, searchQuery))
    ) {
      setActiveFilter(LIVE_SCENARIO_FILTER.ALL);
      setSearchQuery("");
    }
    if (!isControlled) {
      internalSelection.returnToRunning();
    }
    if (onReturnToRunning) {
      onReturnToRunning();
    }
  }, [
    activeFilter,
    activeRunningTrial,
    internalSelection,
    isControlled,
    onReturnToRunning,
    searchQuery,
  ]);

  const handleResetFilters = useCallback(() => {
    setActiveFilter(LIVE_SCENARIO_FILTER.ALL);
    setSearchQuery("");
  }, []);

  const displayedTotal = totalCount ?? trials.length;
  const hasActiveFilterOrSearch =
    activeFilter !== LIVE_SCENARIO_FILTER.ALL || searchQuery.trim().length > 0;
  const searchPlaceholder =
    visibleTrials.length === trials.length
      ? LIVE_SCENARIO_COPY.searchPlaceholder
      : LIVE_SCENARIO_COPY.searchFilteredPlaceholder(
          visibleTrials.length,
          trials.length,
        );

  return (
    <Box
      data-testid="live-scenario-list"
      sx={[
        {
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
          bgcolor: "background.paper",
          borderRight: "1px solid",
          borderColor: "divider",
        },
        ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
      ]}
    >
      <Box
        sx={{
          flexShrink: 0,
          bgcolor: "background.paper",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{
            px: 2,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            component="h2"
            sx={{ typography: "s1", fontWeight: 600, color: "text.primary" }}
          >
            {LIVE_SCENARIO_COPY.columnTitle(displayedTotal)}
          </Typography>

          {activeIsFollowing && (
            <StatusBadge
              status={LIVE_TRIAL_STATE.RUNNING}
              label={LIVE_SCENARIO_COPY.followingLiveLabel}
              variant="dot"
              size="sm"
            />
          )}
          {!activeIsFollowing && activeIsPinned && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: "text.tertiary",
              }}
            >
              {LIVE_SCENARIO_COPY.pinnedLabel}
            </Typography>
          )}
        </Stack>

        {activeCanReturnToRunning && activeRunningTrial && (
          <Box
            data-testid="back-to-running-banner"
            sx={{
              px: 1.5,
              py: 1.25,
              bgcolor: "status.info.bg",
              borderBottom: "1px solid",
              borderColor: "status.info.border",
            }}
          >
            <Stack spacing={1}>
              <StatusBadge
                status={LIVE_TRIAL_STATE.RUNNING}
                label={LIVE_SCENARIO_COPY.backToRunningDetail(
                  activeRunningTrial.scenario_name,
                )}
                variant="dot"
                size="sm"
                sx={{ maxWidth: "100%" }}
              />
              <Button
                variant="contained"
                color="primary"
                size="small"
                fullWidth
                startIcon={
                  <Iconify icon="solar:play-circle-linear" width={15} />
                }
                onClick={handleReturnToRunning}
              >
                {LIVE_SCENARIO_COPY.backToRunningLabel}
              </Button>
            </Stack>
          </Box>
        )}

        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{
            px: 1.5,
            py: 0.75,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Iconify
            icon="solar:magnifer-linear"
            width={15}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
          <InputBase
            value={searchQuery}
            onChange={(event) => setSearchQuery(event.target.value)}
            placeholder={searchPlaceholder}
            inputProps={{ "aria-label": LIVE_SCENARIO_COPY.searchAriaLabel }}
            sx={{ typography: "s1", flex: 1, minWidth: 0 }}
          />
          {searchQuery.length > 0 && (
            <Tooltip arrow title={LIVE_SCENARIO_COPY.clearSearchAriaLabel}>
              <IconButton
                size="small"
                aria-label={LIVE_SCENARIO_COPY.clearSearchAriaLabel}
                onClick={() => setSearchQuery("")}
              >
                <Iconify icon="solar:close-circle-linear" width={15} />
              </IconButton>
            </Tooltip>
          )}
        </Stack>

        <Box
          role="group"
          aria-label={LIVE_SCENARIO_COPY.filterGroupAriaLabel}
          sx={{
            display: "flex",
            flexWrap: "wrap",
            gap: 0.5,
            px: 1.5,
            py: 1,
          }}
        >
          {LIVE_SCENARIO_FILTER_OPTIONS.map((option) => {
            const isFilterActive = activeFilter === option.id;
            const optionCount = filterCounts[option.id] ?? 0;
            return (
              <Box
                key={option.id}
                component="button"
                type="button"
                aria-pressed={isFilterActive}
                data-testid={`live-scenario-filter-${option.id}`}
                onClick={() => setActiveFilter(option.id)}
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                  px: 1,
                  py: 0.375,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: isFilterActive ? "border.strong" : "divider",
                  bgcolor: isFilterActive
                    ? "action.selected"
                    : "background.paper",
                  cursor: "pointer",
                  font: "inherit",
                  transition: "background-color 120ms, border-color 120ms",
                  "&:hover": {
                    bgcolor: isFilterActive
                      ? "action.selected"
                      : "action.hover",
                  },
                  "&:focus-visible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                    outlineOffset: 1,
                  },
                }}
              >
                <Typography
                  component="span"
                  sx={{
                    typography: "s3",
                    fontWeight: isFilterActive ? 600 : 500,
                    whiteSpace: "nowrap",
                    color: isFilterActive
                      ? "text.primary"
                      : option.role
                        ? `status.${option.role}.fg`
                        : "text.secondary",
                  }}
                >
                  {option.label}
                </Typography>
                <Typography
                  component="span"
                  sx={{
                    typography: "s3",
                    fontWeight: 500,
                    fontVariantNumeric: "tabular-nums",
                    color: "text.tertiary",
                  }}
                >
                  {optionCount}
                </Typography>
              </Box>
            );
          })}
        </Box>
      </Box>

      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
        {loading && trials.length === 0 ? (
          <LoadingRows />
        ) : trials.length === 0 ? (
          <EmptyState
            icon="solar:checklist-minimalistic-linear"
            title={LIVE_SCENARIO_COPY.emptyRunTitle}
            body={LIVE_SCENARIO_COPY.emptyRunBody}
          />
        ) : visibleTrials.length === 0 ? (
          <Stack alignItems="center" spacing={1.25} sx={{ px: 2, py: 4 }}>
            <Typography
              sx={{
                typography: "s1",
                color: "text.secondary",
                textAlign: "center",
              }}
            >
              {LIVE_SCENARIO_COPY.emptyFilterTitle}
            </Typography>
            {hasActiveFilterOrSearch && (
              <Button
                variant="outlined"
                size="small"
                onClick={handleResetFilters}
              >
                {LIVE_SCENARIO_COPY.resetFiltersLabel}
              </Button>
            )}
          </Stack>
        ) : (
          <Box role="list" aria-label={LIVE_SCENARIO_COPY.listAriaLabel}>
            {visibleTrials.map((trial) => (
              <LiveScenarioRow
                key={trial.call_execution_id}
                trial={trial}
                isSelected={trial.call_execution_id === activeSelectedTrialId}
                onSelect={handleSelectTrial}
              />
            ))}
          </Box>
        )}
      </Box>
    </Box>
  );
}

LiveScenarioList.propTypes = {
  trials: PropTypes.arrayOf(
    PropTypes.shape({
      call_execution_id: PropTypes.string.isRequired,
      scenario_id: PropTypes.string,
      scenario_key: PropTypes.string,
      scenario_name: PropTypes.string.isRequired,
      persona_label: PropTypes.string,
      trial_index: PropTypes.number,
      critical: PropTypes.bool,
      state: PropTypes.string.isRequired,
      verdict: PropTypes.string,
      ended_reason: PropTypes.shape({
        code: PropTypes.string,
        domain: PropTypes.string,
        text: PropTypes.string,
      }),
      started_at: PropTypes.string,
      ended_at: PropTypes.string,
      turn_count: PropTypes.number,
    }),
  ),
  totalCount: PropTypes.number,
  selectedTrialId: PropTypes.string,
  onSelectTrial: PropTypes.func,
  onReturnToRunning: PropTypes.func,
  isPinned: PropTypes.bool,
  isFollowing: PropTypes.bool,
  runningTrial: PropTypes.object,
  canReturnToRunning: PropTypes.bool,
  loading: PropTypes.bool,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
