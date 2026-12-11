import PropTypes from "prop-types";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import {
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  InputAdornment,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import StatusBadge from "src/components/status-badge/StatusBadge";
import EmptyState from "src/sections/simulate/environments/components/EmptyState";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";

import {
  LIVE_SCENARIO_COPY,
  LIVE_SCENARIO_ESTIMATED_REASON_ROW_HEIGHT,
  LIVE_SCENARIO_ESTIMATED_ROW_HEIGHT,
  LIVE_SCENARIO_FILTER,
  LIVE_SCENARIO_FILTER_OPTIONS,
  LIVE_SCENARIO_INITIAL_VIEWPORT_HEIGHT,
  LIVE_SCENARIO_INITIAL_VIEWPORT_WIDTH,
  LIVE_SCENARIO_SKELETON_COUNT,
  LIVE_SCENARIO_VIRTUAL_OVERSCAN,
  LIVE_TRIAL_STATE_META,
  LIVE_TRIAL_VERDICT_META,
  countLiveScenarioFilters,
  isNonAgentEndedReason,
  matchesLiveScenarioFilter,
  matchesLiveScenarioSearch,
  resolveLiveTrialVerdict,
} from "./liveScenarioList.constants";
import { formatTrialAttemptLabel } from "./liveRunView.constants";
import useLiveTrialSelection from "./useLiveTrialSelection";

const LiveScenarioRow = memo(function LiveScenarioRow({
  trial,
  isSelected,
  onSelect,
}) {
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
      ? formatTrialAttemptLabel(trial.trial_index, trial.attempt_number)
      : null,
    trial.turn_count > 0
      ? LIVE_SCENARIO_COPY.turnCountLabel(trial.turn_count)
      : null,
  ].filter(Boolean);

  const handleClick = useCallback(() => {
    onSelect(trial);
  }, [onSelect, trial]);

  const endedReasonBlock = endedReasonText ? (
    <Box
      data-testid="trial-ended-reason-container"
      data-ended-reason-domain={trial.ended_reason?.domain ?? ""}
      data-non-agent-reason={nonAgentReason ? "true" : "false"}
      sx={{
        mt: 0.75,
        px: 1,
        py: 0.75,
        borderRadius: 1,
        bgcolor: nonAgentReason ? "background.neutral" : "status.danger.bg",
        border: 1,
        borderColor: nonAgentReason ? "divider" : "status.danger.border",
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={0.75}>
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
      component="button"
      type="button"
      onClick={handleClick}
      aria-current={isSelected ? "true" : undefined}
      data-testid={`live-scenario-row-${trial.call_execution_id}`}
      data-trial-state={trial.state}
      data-trial-verdict={verdict ?? ""}
      sx={{
        display: "block",
        width: "100%",
        textAlign: "left",
        border: 0,
        borderLeftWidth: 3,
        borderLeftStyle: "solid",
        borderLeftColor: isSelected
          ? trial.state === LIVE_TRIAL_STATE.RUNNING
            ? "status.info.solid"
            : "text.primary"
          : "transparent",
        m: 0,
        pl: 1.75,
        pr: 2,
        py: 1.25,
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
            <Chip
              component="span"
              size="small"
              color="warning"
              data-testid="trial-critical-marker"
              icon={<Iconify icon="solar:danger-triangle-linear" width={12} />}
              label={LIVE_SCENARIO_COPY.criticalLabel}
              sx={{ flexShrink: 0 }}
            />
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
  );
});

LiveScenarioRow.propTypes = {
  trial: PropTypes.shape({
    call_execution_id: PropTypes.string.isRequired,
    scenario_key: PropTypes.string,
    scenario_name: PropTypes.string.isRequired,
    persona_label: PropTypes.string,
    trial_index: PropTypes.number,
    attempt_number: PropTypes.number,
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
      divider={<Box sx={{ borderBottom: 1, borderColor: "divider" }} />}
    >
      {Array.from({ length: LIVE_SCENARIO_SKELETON_COUNT }, (_, index) => (
        <Box key={index} sx={{ px: 2, py: 1.5 }}>
          <Skeleton variant="text" width="72%" />
          <Skeleton variant="text" width="54%" sx={{ mt: 0.25 }} />
          <Stack
            direction="row"
            justifyContent="space-between"
            sx={{ mt: 0.75 }}
          >
            <Skeleton variant="rounded" width="24%" height={16} />
            <Skeleton variant="rounded" width="20%" height={18} />
          </Stack>
        </Box>
      ))}
    </Stack>
  );
}

/**
 * Left-column live scenario list for an active simulation run.
 * Keeps execution state strictly separated from verdict, displays plain-English
 * ended-reason text for non-agent/infra failures, supports DS search + filter
 * chips, virtualizes large trial lists with `@tanstack/react-virtual` and
 * memoized rows, and wires URL `?trial=` selection with auto-follow and a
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
  trialNotFoundNotice,
  onDismissTrialNotFound,
  loading = false,
  sx,
}) {
  const isControlled = selectedTrialId !== undefined;
  const {
    selectedTrialId: internalSelectedTrialId,
    runningTrial: internalRunningTrial,
    isPinned: internalIsPinned,
    trialNotFoundNotice: internalTrialNotFoundNotice,
    dismissTrialNotFoundNotice: internalDismissTrialNotFoundNotice,
    selectTrial: internalSelectTrial,
    returnToRunning: internalReturnToRunning,
  } = useLiveTrialSelection({
    trials,
    loading,
    syncUrl: !isControlled,
  });

  const [activeFilter, setActiveFilter] = useState(LIVE_SCENARIO_FILTER.ALL);
  const [searchQuery, setSearchQuery] = useState("");
  const [pendingScrollTrialId, setPendingScrollTrialId] = useState(null);
  const scrollContainerRef = useRef(null);

  const activeSelectedTrialId = isControlled
    ? selectedTrialId
    : internalSelectedTrialId;
  const activeRunningTrial =
    runningTrial !== undefined ? runningTrial : internalRunningTrial;

  const activeSelectedTrial = useMemo(
    () =>
      trials.find(
        (trial) => trial.call_execution_id === activeSelectedTrialId,
      ) ?? null,
    [trials, activeSelectedTrialId],
  );

  const activeIsPinned = isPinned !== undefined ? isPinned : internalIsPinned;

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

  const activeTrialNotFoundNotice =
    trialNotFoundNotice !== undefined
      ? trialNotFoundNotice
      : internalTrialNotFoundNotice;

  const handleDismissTrialNotFound = useCallback(() => {
    if (onDismissTrialNotFound) {
      onDismissTrialNotFound();
    } else {
      internalDismissTrialNotFoundNotice();
    }
  }, [internalDismissTrialNotFoundNotice, onDismissTrialNotFound]);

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

  const hasActiveFilterOrSearch =
    activeFilter !== LIVE_SCENARIO_FILTER.ALL || searchQuery.trim().length > 0;

  const isSelectedTrialHidden = Boolean(
    activeSelectedTrial &&
      hasActiveFilterOrSearch &&
      !visibleTrials.some(
        (trial) =>
          trial.call_execution_id === activeSelectedTrial.call_execution_id,
      ),
  );

  const estimateRowSize = useCallback(
    (index) =>
      visibleTrials[index]?.ended_reason?.text
        ? LIVE_SCENARIO_ESTIMATED_REASON_ROW_HEIGHT
        : LIVE_SCENARIO_ESTIMATED_ROW_HEIGHT,
    [visibleTrials],
  );

  const measureRowElement = useCallback(
    (element) => {
      const measuredHeight = element.getBoundingClientRect().height;
      if (measuredHeight > 0) {
        return measuredHeight;
      }
      const index = Number(element.getAttribute("data-index"));
      return estimateRowSize(index);
    },
    [estimateRowSize],
  );

  const getVirtualItemKey = useCallback(
    (index) => visibleTrials[index]?.call_execution_id ?? index,
    [visibleTrials],
  );

  const observeScrollElementRect = useCallback((instance, callback) => {
    const element = instance.scrollElement;
    if (!element) {
      return undefined;
    }
    const notifyRect = () => {
      const rect = element.getBoundingClientRect();
      callback({
        width:
          rect.width > 0 ? rect.width : LIVE_SCENARIO_INITIAL_VIEWPORT_WIDTH,
        height:
          rect.height > 0 ? rect.height : LIVE_SCENARIO_INITIAL_VIEWPORT_HEIGHT,
      });
    };
    notifyRect();
    if (typeof ResizeObserver === "undefined") {
      return undefined;
    }
    const resizeObserver = new ResizeObserver(notifyRect);
    resizeObserver.observe(element);
    return () => resizeObserver.disconnect();
  }, []);

  const virtualizer = useVirtualizer({
    count: visibleTrials.length,
    getScrollElement: () => scrollContainerRef.current,
    getItemKey: getVirtualItemKey,
    estimateSize: estimateRowSize,
    measureElement: measureRowElement,
    observeElementRect: observeScrollElementRect,
    overscan: LIVE_SCENARIO_VIRTUAL_OVERSCAN,
    initialRect: {
      width: LIVE_SCENARIO_INITIAL_VIEWPORT_WIDTH,
      height: LIVE_SCENARIO_INITIAL_VIEWPORT_HEIGHT,
    },
  });

  useEffect(() => {
    if (!pendingScrollTrialId) {
      return;
    }
    const targetIndex = visibleTrials.findIndex(
      (trial) => trial.call_execution_id === pendingScrollTrialId,
    );
    if (targetIndex >= 0) {
      virtualizer.scrollToIndex(targetIndex, { align: "center" });
    }
    setPendingScrollTrialId(null);
  }, [pendingScrollTrialId, virtualizer, visibleTrials]);

  const handleSelectTrial = useCallback(
    (trial) => {
      if (!isControlled) {
        internalSelectTrial(trial.call_execution_id);
      }
      if (onSelectTrial) {
        onSelectTrial(trial.call_execution_id, trial);
      }
    },
    [internalSelectTrial, isControlled, onSelectTrial],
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
    if (activeRunningTrial) {
      setPendingScrollTrialId(activeRunningTrial.call_execution_id);
    }
    if (!isControlled) {
      internalReturnToRunning();
    }
    if (onReturnToRunning) {
      onReturnToRunning();
    }
  }, [
    activeFilter,
    activeRunningTrial,
    internalReturnToRunning,
    isControlled,
    onReturnToRunning,
    searchQuery,
  ]);

  const handleResetFilters = useCallback(() => {
    setActiveFilter(LIVE_SCENARIO_FILTER.ALL);
    setSearchQuery("");
  }, []);

  const handleShowSelectedTrial = useCallback(() => {
    setActiveFilter(LIVE_SCENARIO_FILTER.ALL);
    setSearchQuery("");
    if (activeSelectedTrial) {
      setPendingScrollTrialId(activeSelectedTrial.call_execution_id);
    }
  }, [activeSelectedTrial]);

  const handleSearchChange = useCallback((event) => {
    setSearchQuery(event.target.value);
  }, []);

  const handleClearSearch = useCallback(() => {
    setSearchQuery("");
  }, []);

  const searchInputProps = useMemo(
    () =>
      searchQuery.length > 0
        ? {
            endAdornment: (
              <InputAdornment position="end">
                <Tooltip arrow title={LIVE_SCENARIO_COPY.clearSearchAriaLabel}>
                  <IconButton
                    size="small"
                    edge="end"
                    aria-label={LIVE_SCENARIO_COPY.clearSearchAriaLabel}
                    onClick={handleClearSearch}
                  >
                    <Iconify icon="solar:close-circle-linear" width={15} />
                  </IconButton>
                </Tooltip>
              </InputAdornment>
            ),
          }
        : undefined,
    [handleClearSearch, searchQuery.length],
  );

  const displayedTotal = totalCount ?? trials.length;
  const searchPlaceholder =
    visibleTrials.length === trials.length
      ? LIVE_SCENARIO_COPY.searchPlaceholder
      : LIVE_SCENARIO_COPY.searchFilteredPlaceholder(
          visibleTrials.length,
          trials.length,
        );
  const virtualItems = virtualizer.getVirtualItems();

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
          borderRight: 1,
          borderColor: "divider",
        },
        ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
      ]}
    >
      <Box
        sx={{
          flexShrink: 0,
          bgcolor: "background.paper",
          borderBottom: 1,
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
            borderBottom: 1,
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

        {activeTrialNotFoundNotice && (
          <Box
            data-testid="trial-not-found-notice"
            sx={{
              px: 1.5,
              py: 1,
              borderBottom: 1,
              borderColor: "divider",
            }}
          >
            <Alert severity="warning" onClose={handleDismissTrialNotFound}>
              {activeTrialNotFoundNotice}
            </Alert>
          </Box>
        )}

        {activeCanReturnToRunning && activeRunningTrial && (
          <Box
            data-testid="back-to-running-banner"
            sx={{
              px: 1.5,
              py: 1.25,
              bgcolor: "status.info.bg",
              borderBottom: 1,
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

        <ListToolbar
          sx={{
            px: 1.5,
            pt: 1,
            pb: 1,
            borderBottom: 1,
            borderColor: "divider",
          }}
        >
          <FormSearchField
            fullWidth
            searchQuery={searchQuery}
            onChange={handleSearchChange}
            placeholder={searchPlaceholder}
            inputProps={{ "aria-label": LIVE_SCENARIO_COPY.searchAriaLabel }}
            InputProps={searchInputProps}
          />
        </ListToolbar>

        <Box
          role="group"
          aria-label={LIVE_SCENARIO_COPY.filterGroupAriaLabel}
          sx={{
            display: "flex",
            flexWrap: "wrap",
            gap: 0.75,
            px: 1.5,
            py: 1,
          }}
        >
          {LIVE_SCENARIO_FILTER_OPTIONS.map((option) => {
            const isFilterActive = activeFilter === option.id;
            const optionCount = filterCounts[option.id] ?? 0;
            return (
              <Chip
                key={option.id}
                size="small"
                clickable
                variant={isFilterActive ? "filled" : "outlined"}
                color={isFilterActive ? option.chipColor : "default"}
                aria-pressed={isFilterActive}
                data-testid={`live-scenario-filter-${option.id}`}
                onClick={() => setActiveFilter(option.id)}
                label={
                  <Stack direction="row" alignItems="center" spacing={0.5}>
                    <Box component="span">{option.label}</Box>
                    <Box
                      component="span"
                      sx={{
                        fontVariantNumeric: "tabular-nums",
                        opacity: 0.75,
                      }}
                    >
                      {optionCount}
                    </Box>
                  </Stack>
                }
                sx={{
                  borderColor:
                    isFilterActive && option.chipColor === "default"
                      ? "border.strong"
                      : undefined,
                  color:
                    isFilterActive && option.chipColor === "default"
                      ? "text.primary"
                      : undefined,
                }}
              />
            );
          })}
        </Box>

        {isSelectedTrialHidden && (
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            spacing={1}
            data-testid="selected-trial-hidden-hint"
            sx={{
              px: 1.5,
              py: 0.75,
              bgcolor: "background.neutral",
              borderTop: 1,
              borderColor: "divider",
            }}
          >
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.secondary", minWidth: 0 }}
            >
              {LIVE_SCENARIO_COPY.selectedTrialHiddenHint}
            </Typography>
            <Button
              size="small"
              variant="text"
              onClick={handleShowSelectedTrial}
            >
              {LIVE_SCENARIO_COPY.showHiddenTrialLabel}
            </Button>
          </Stack>
        )}
      </Box>

      <Box
        ref={scrollContainerRef}
        data-testid="live-scenario-scroll-container"
        sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}
      >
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
          <Box
            role="list"
            aria-label={LIVE_SCENARIO_COPY.listAriaLabel}
            sx={{
              position: "relative",
              width: "100%",
              height: virtualizer.getTotalSize(),
            }}
          >
            {virtualItems.map((virtualItem) => {
              const trial = visibleTrials[virtualItem.index];
              if (!trial) {
                return null;
              }
              return (
                <Box
                  key={virtualItem.key}
                  data-index={virtualItem.index}
                  ref={virtualizer.measureElement}
                  role="listitem"
                  sx={{
                    position: "absolute",
                    top: 0,
                    left: 0,
                    width: "100%",
                    transform: `translateY(${virtualItem.start}px)`,
                    borderBottom: 1,
                    borderColor: "divider",
                  }}
                >
                  <LiveScenarioRow
                    trial={trial}
                    isSelected={
                      trial.call_execution_id === activeSelectedTrialId
                    }
                    onSelect={handleSelectTrial}
                  />
                </Box>
              );
            })}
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
      attempt_number: PropTypes.number,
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
  trialNotFoundNotice: PropTypes.string,
  onDismissTrialNotFound: PropTypes.func,
  loading: PropTypes.bool,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
