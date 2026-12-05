import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { LoadingButton } from "@mui/lab";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Divider,
  InputAdornment,
  List,
  ListItemButton,
  Popover,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { useDebounce } from "src/hooks/use-debounce";
import { paths } from "src/routes/paths";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import { useEnvironmentVersions } from "src/api/simulate-environments/versions";
import {
  RUN_GROUP_MAX_ENVIRONMENTS,
  clearPendingRunGroupSubmission,
  getPendingRunGroupSubmission,
  resolveOrCreatePendingRunGroupSubmission,
  runGroupCandidatesKey,
  useCreateRunGroup,
} from "src/api/simulate-environments/runGroups";
import { harnessEnvToRow } from "../../helpers/harnessJobToRow";
import { STATUS_META as ENV_STATUS_META } from "../../myEnvironments.constants";
import {
  RUN_GROUP_COPY,
  summarizeRunGroupCreateResponse,
} from "../runs/detail/live/runGroups.constants";

const CANDIDATE_PAGE_SIZE = 20;
const SEARCH_DEBOUNCE_MS = 200;

function extractErrorMessage(error) {
  if (!error) {
    return RUN_GROUP_COPY.picker.requestFailedFallback;
  }
  return (
    error.detail ||
    error.message ||
    error.error ||
    RUN_GROUP_COPY.picker.requestFailedFallback
  );
}

function buildCandidateMetadata(candidate) {
  const parts = [];
  if (candidate.envVersion) {
    parts.push(`env ${candidate.envVersion}`);
  }
  if (typeof candidate.scenarios === "number") {
    parts.push(RUN_GROUP_COPY.picker.scenarioCount(candidate.scenarios));
  }
  return parts.join(" · ");
}

function resolveAgentVersionLabel(defaultVersion, env) {
  if (defaultVersion?.label) {
    return defaultVersion.label;
  }
  if (env?.agentVersion?.version_number != null) {
    return `v${env.agentVersion.version_number}`;
  }
  if (env?.testSubject?.active_version) {
    return env.testSubject.active_version;
  }
  return null;
}

/**
 * @param {{
 *   open: boolean;
 *   onClose: () => void;
 *   anchorEl?: HTMLElement | null;
 *   env: Record<string, any>;
 *   trials?: number;
 *   agentVersionId?: string | null;
 *   onGroupStarted?: (outcome: any, firstRunUrl: string) => void;
 * }} props
 */
export default function RunInMoreEnvironmentsDialog({
  open,
  onClose,
  anchorEl = null,
  env,
  trials = 1,
  agentVersionId: explicitAgentVersionId = null,
  onGroupStarted,
}) {
  const navigate = useNavigate();
  const [selectedEnvironments, setSelectedEnvironments] = useState([]);
  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(1);
  const [submitError, setSubmitError] = useState(null);
  const [submissionOutcome, setSubmissionOutcome] = useState(null);
  const [pendingSubmission, setPendingSubmission] = useState(null);

  const debouncedSearch = useDebounce(searchQuery.trim(), SEARCH_DEBOUNCE_MS);
  const createMutation = useCreateRunGroup();

  const currentAgentId = env?.testSubject?.id ?? null;

  const needsVersionsQuery = Boolean(
    open &&
      env?.id &&
      currentAgentId &&
      !explicitAgentVersionId &&
      (env?.versioning?.enabled ||
        (!env?.agentVersion?.id && env?.versioning?.enabled !== false)),
  );

  const versionsQuery = useEnvironmentVersions(env?.id, {
    enabled: needsVersionsQuery,
  });

  const defaultAgentVersion = versionsQuery.data?.defaults?.agent ?? null;
  const isAgentVersionLoading = Boolean(
    needsVersionsQuery && versionsQuery.isPending && !explicitAgentVersionId,
  );
  const isAgentVersionError = Boolean(
    needsVersionsQuery && versionsQuery.isError && !explicitAgentVersionId,
  );
  const resolvedAgentVersionId = explicitAgentVersionId
    ? explicitAgentVersionId
    : needsVersionsQuery
      ? isAgentVersionLoading || isAgentVersionError
        ? null
        : defaultAgentVersion?.id ?? env?.agentVersion?.id ?? null
      : env?.agentVersion?.id ?? null;
  const resolvedAgentVersionLabel = resolveAgentVersionLabel(
    needsVersionsQuery && !isAgentVersionError ? defaultAgentVersion : null,
    env,
  );

  const candidatesQuery = useQuery({
    queryKey: runGroupCandidatesKey({
      agentDefinitionId: currentAgentId,
      search: debouncedSearch,
      page,
      limit: CANDIDATE_PAGE_SIZE,
    }),
    queryFn: () =>
      listHarnessEnvironments({
        page,
        limit: CANDIDATE_PAGE_SIZE,
        search: debouncedSearch || undefined,
        agentDefinitionId: currentAgentId,
      }),
    enabled: Boolean(open && currentAgentId),
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
  });

  useEffect(() => {
    setPage(1);
  }, [debouncedSearch, env?.id]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setSearchQuery("");
    setPage(1);
    setSubmitError(null);
    setSubmissionOutcome(null);

    const storedPending = getPendingRunGroupSubmission(env?.id);
    if (
      storedPending &&
      storedPending.payload &&
      storedPending.idempotencyKey &&
      Array.isArray(storedPending.selectedEnvironments) &&
      storedPending.selectedEnvironments.length > 0
    ) {
      setPendingSubmission(storedPending);
      setSelectedEnvironments(storedPending.selectedEnvironments);
    } else {
      setPendingSubmission(null);
      setSelectedEnvironments([]);
    }
  }, [open, env?.id]);

  const candidateRows = useMemo(() => {
    if (!currentAgentId) {
      return [];
    }
    const rawItems = Array.isArray(candidatesQuery.data?.results)
      ? candidatesQuery.data.results
      : [];

    return rawItems
      .filter(
        (item) =>
          item?.id && item.id !== env?.id && item?.agent?.id === currentAgentId,
      )
      .map((item) => harnessEnvToRow(item));
  }, [candidatesQuery.data, currentAgentId, env?.id]);

  const totalPages = useMemo(() => {
    const serverTotalPages = candidatesQuery.data?.total_pages;
    if (typeof serverTotalPages === "number" && serverTotalPages >= 1) {
      return serverTotalPages;
    }
    const totalCount = candidatesQuery.data?.count ?? 0;
    if (totalCount > 0) {
      return Math.ceil(totalCount / CANDIDATE_PAGE_SIZE);
    }
    return 1;
  }, [candidatesQuery.data]);

  const selectedIdSet = useMemo(
    () => new Set(selectedEnvironments.map((item) => item.id)),
    [selectedEnvironments],
  );

  const hasPendingSubmission = Boolean(
    pendingSubmission?.payload && pendingSubmission?.idempotencyKey,
  );
  const displayedTrials = hasPendingSubmission
    ? pendingSubmission.payload.trials ?? pendingSubmission.trials ?? trials
    : trials;
  const displayedAgentVersionLabel = hasPendingSubmission
    ? pendingSubmission.agentVersionLabel ?? resolvedAgentVersionLabel
    : resolvedAgentVersionLabel;

  const maxAdditionalSelections = Math.max(0, RUN_GROUP_MAX_ENVIRONMENTS - 1);
  const totalSelectedCount = hasPendingSubmission
    ? pendingSubmission.payload.environment_ids.length
    : 1 + selectedEnvironments.length;
  const hasSelection = hasPendingSubmission
    ? pendingSubmission.payload.environment_ids.length > 1
    : selectedEnvironments.length > 0;
  const atSelectionLimit =
    selectedEnvironments.length >= maxAdditionalSelections;
  const isSubmitting = createMutation.isPending;

  const showAgentVersionLoading = Boolean(
    !hasPendingSubmission && currentAgentId && isAgentVersionLoading,
  );
  const showAgentVersionError = Boolean(
    !hasPendingSubmission &&
      currentAgentId &&
      !isAgentVersionLoading &&
      !resolvedAgentVersionId,
  );
  const isSubmitDisabled =
    isSubmitting ||
    (!hasPendingSubmission &&
      (!hasSelection ||
        !currentAgentId ||
        isAgentVersionLoading ||
        !resolvedAgentVersionId));

  const environmentNamesById = useMemo(() => {
    const map = new Map();
    if (env?.id) {
      map.set(env.id, env.name || env.id);
    }
    for (const selected of selectedEnvironments) {
      map.set(selected.id, selected.name || selected.id);
    }
    for (const candidate of candidateRows) {
      map.set(candidate.id, candidate.name || candidate.id);
    }
    return map;
  }, [candidateRows, env?.id, env?.name, selectedEnvironments]);

  const handleToggleEnvironment = (candidate) => {
    if (isSubmitting || hasPendingSubmission) {
      return;
    }
    setSubmitError(null);
    setSubmissionOutcome(null);
    setSelectedEnvironments((previous) => {
      if (previous.some((item) => item.id === candidate.id)) {
        return previous.filter((item) => item.id !== candidate.id);
      }
      if (previous.length >= maxAdditionalSelections) {
        return previous;
      }
      return [...previous, { id: candidate.id, name: candidate.name }];
    });
  };

  const handleDiscardPending = () => {
    if (isSubmitting) {
      return;
    }
    clearPendingRunGroupSubmission(env?.id);
    setPendingSubmission(null);
    setSubmitError(null);
    setSubmissionOutcome(null);
  };

  const handleClose = () => {
    if (isSubmitting) {
      return;
    }
    onClose?.();
  };

  const handleSubmit = async () => {
    if (isSubmitDisabled || !env?.id) {
      return;
    }

    let submissionToSend = pendingSubmission;
    if (!hasPendingSubmission) {
      if (!currentAgentId || !resolvedAgentVersionId || !hasSelection) {
        return;
      }
      const environmentIds = [
        env.id,
        ...selectedEnvironments.map((item) => item.id),
      ];
      submissionToSend = resolveOrCreatePendingRunGroupSubmission(env.id, {
        environmentIds,
        selectedEnvironments,
        trials,
        agentVersionId: resolvedAgentVersionId,
        agentVersionLabel: resolvedAgentVersionLabel,
      });
      setPendingSubmission(submissionToSend);
    }

    setSubmitError(null);
    setSubmissionOutcome(null);

    try {
      const response = await createMutation.mutateAsync({
        payload: submissionToSend.payload,
        idempotencyKey: submissionToSend.idempotencyKey,
      });

      clearPendingRunGroupSubmission(env.id);
      setPendingSubmission(null);

      const outcome = summarizeRunGroupCreateResponse(
        response,
        environmentNamesById,
      );

      if (outcome.startedRuns.length === 0) {
        setSubmissionOutcome({ ...outcome, firstRunUrl: null });
        return;
      }

      const firstStarted = outcome.startedRuns[0];
      const firstRunUrl = paths.dashboard.simulate.environments.execution(
        firstStarted.environmentId,
        firstStarted.runTestId,
        firstStarted.testExecutionId,
      );

      if (outcome.failedRuns.length > 0) {
        const failedSummary = outcome.failedRuns
          .map(
            (failedRun) => `${failedRun.environmentName}: ${failedRun.message}`,
          )
          .join("; ");
        setSubmissionOutcome({ ...outcome, firstRunUrl });
        enqueueSnackbar(
          RUN_GROUP_COPY.picker.partialFailureNotice(
            outcome.startedRuns.length,
            outcome.totalCount,
            failedSummary,
          ),
          { variant: "warning" },
        );
        onGroupStarted?.(outcome, firstRunUrl);
        navigate(firstRunUrl, {
          state: {
            groupId: outcome.groupId,
            memberCount: outcome.totalCount,
            partialFailures: outcome.failedRuns,
          },
        });
        return;
      }

      onGroupStarted?.(outcome, firstRunUrl);
      onClose?.();
      navigate(firstRunUrl, {
        state: {
          groupId: outcome.groupId,
          memberCount: outcome.totalCount,
        },
      });
    } catch (error) {
      setSubmitError(extractErrorMessage(error));
    }
  };

  const hasPreviousPage = page > 1;
  const hasNextPage = Boolean(candidatesQuery.data?.next) || page < totalPages;
  const showPagination =
    !candidatesQuery.isLoading && !candidatesQuery.isError && totalPages > 1;

  const pickerBody = (
    <Box
      role={anchorEl ? "dialog" : undefined}
      aria-labelledby={anchorEl ? "run-in-more-environments-title" : undefined}
      sx={{ p: 2 }}
    >
      <Stack spacing={1.5}>
        <Stack spacing={0.5}>
          <Typography
            id="run-in-more-environments-title"
            sx={{ typography: "m3", fontWeight: 600 }}
          >
            {RUN_GROUP_COPY.picker.title}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {RUN_GROUP_COPY.picker.subtitle}
          </Typography>
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{
            px: 1.25,
            py: 0.75,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.neutral",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            minWidth={0}
          >
            <Iconify
              icon="solar:layers-linear"
              width={15}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
              {env?.name}
            </Typography>
          </Stack>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ flexShrink: 0 }}
          >
            {showAgentVersionLoading ? (
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.5}
                data-testid="run-group-agent-version-loading"
              >
                <CircularProgress size={12} />
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {RUN_GROUP_COPY.picker.agentVersionLoading}
                </Typography>
              </Stack>
            ) : (
              displayedAgentVersionLabel && (
                <Typography
                  data-testid="run-group-agent-version"
                  sx={{ typography: "s3", color: "text.secondary" }}
                >
                  {RUN_GROUP_COPY.picker.agentVersionBadge(
                    displayedAgentVersionLabel,
                  )}
                </Typography>
              )
            )}
            <Typography
              data-testid="run-group-trials-summary"
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              · {RUN_GROUP_COPY.picker.trialsSummary(displayedTrials)}
            </Typography>
          </Stack>
        </Stack>

        {hasPendingSubmission && (
          <Alert
            severity="info"
            data-testid="run-group-pending-notice"
            action={
              <Button
                size="small"
                color="inherit"
                data-testid="run-group-discard-pending"
                disabled={isSubmitting}
                onClick={handleDiscardPending}
              >
                {RUN_GROUP_COPY.picker.discardPending}
              </Button>
            }
          >
            {RUN_GROUP_COPY.picker.pendingSubmissionNotice}
          </Alert>
        )}

        {showAgentVersionError && (
          <Alert
            severity="error"
            data-testid="run-group-agent-version-error"
            action={
              needsVersionsQuery ? (
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => versionsQuery.refetch()}
                >
                  {RUN_GROUP_COPY.picker.retryLoad}
                </Button>
              ) : undefined
            }
          >
            {isAgentVersionError
              ? RUN_GROUP_COPY.picker.agentVersionError
              : RUN_GROUP_COPY.picker.agentVersionUnavailable}
          </Alert>
        )}

        {!currentAgentId && (
          <Box
            data-testid="run-group-no-agent"
            sx={{
              py: 2.5,
              px: 2,
              textAlign: "center",
              border: "1px dashed",
              borderColor: "divider",
              borderRadius: "8px",
            }}
          >
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {RUN_GROUP_COPY.picker.noAgentConnected}
            </Typography>
          </Box>
        )}

        {currentAgentId && (
          <TextField
            size="small"
            fullWidth
            value={searchQuery}
            onChange={(event) => setSearchQuery(event.target.value)}
            placeholder={RUN_GROUP_COPY.picker.searchPlaceholder}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifer-linear"
                    width={15}
                    sx={{ color: "text.secondary" }}
                  />
                </InputAdornment>
              ),
            }}
          />
        )}

        {currentAgentId && candidatesQuery.isLoading && (
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="center"
            spacing={1}
            sx={{ py: 3 }}
          >
            <CircularProgress size={16} />
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {RUN_GROUP_COPY.picker.loading}
            </Typography>
          </Stack>
        )}

        {currentAgentId &&
          candidatesQuery.isError &&
          !candidatesQuery.isLoading && (
            <Alert
              severity="error"
              action={
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => candidatesQuery.refetch()}
                >
                  {RUN_GROUP_COPY.picker.retryLoad}
                </Button>
              }
            >
              {RUN_GROUP_COPY.picker.loadError}
            </Alert>
          )}

        {currentAgentId &&
          !candidatesQuery.isLoading &&
          !candidatesQuery.isError &&
          candidateRows.length === 0 && (
            <Box
              sx={{
                py: 2.5,
                px: 2,
                textAlign: "center",
                border: "1px dashed",
                borderColor: "divider",
                borderRadius: "8px",
              }}
            >
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {debouncedSearch
                  ? RUN_GROUP_COPY.picker.emptySearch
                  : RUN_GROUP_COPY.picker.emptyList}
              </Typography>
            </Box>
          )}

        {currentAgentId &&
          !candidatesQuery.isLoading &&
          !candidatesQuery.isError &&
          candidateRows.length > 0 && (
            <List
              disablePadding
              aria-label={RUN_GROUP_COPY.picker.title}
              sx={{
                maxHeight: 240,
                overflowY: "auto",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
              }}
            >
              {candidateRows.map((candidate, index) => {
                const isSelected = selectedIdSet.has(candidate.id);
                const isDisabledByLimit = !isSelected && atSelectionLimit;
                const rowDisabled =
                  isDisabledByLimit || isSubmitting || hasPendingSubmission;
                const metadata = buildCandidateMetadata(candidate);

                return (
                  <ListItemButton
                    key={candidate.id}
                    dense
                    selected={isSelected}
                    disabled={rowDisabled}
                    onClick={() => handleToggleEnvironment(candidate)}
                    sx={{
                      py: 0.75,
                      px: 1.25,
                      borderBottom:
                        index < candidateRows.length - 1 ? "1px solid" : "none",
                      borderColor: "divider",
                      "&.Mui-selected": {
                        bgcolor: "action.selected",
                      },
                    }}
                  >
                    <Checkbox
                      size="small"
                      edge="start"
                      checked={isSelected}
                      disabled={rowDisabled}
                      tabIndex={-1}
                      disableRipple
                      inputProps={{ "aria-label": candidate.name }}
                    />
                    <Stack
                      direction="row"
                      alignItems="center"
                      justifyContent="space-between"
                      spacing={1}
                      sx={{ flex: 1, minWidth: 0 }}
                    >
                      <Box minWidth={0}>
                        <Typography
                          noWrap
                          sx={{
                            typography: "s2",
                            fontWeight: isSelected ? 600 : 500,
                            color: "text.primary",
                          }}
                        >
                          {candidate.name}
                        </Typography>
                        {metadata && (
                          <Typography
                            noWrap
                            sx={{ typography: "s3", color: "text.secondary" }}
                          >
                            {metadata}
                          </Typography>
                        )}
                      </Box>
                      {candidate.status && (
                        <Box sx={{ flexShrink: 0 }}>
                          <StatusBadge
                            status={candidate.status}
                            label={ENV_STATUS_META[candidate.status]?.label}
                            role={ENV_STATUS_META[candidate.status]?.role}
                          />
                        </Box>
                      )}
                    </Stack>
                  </ListItemButton>
                );
              })}
            </List>
          )}

        {showPagination && (
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            data-testid="run-group-pagination"
          >
            <Button
              size="small"
              variant="text"
              disabled={!hasPreviousPage || candidatesQuery.isFetching}
              onClick={() => setPage((current) => Math.max(1, current - 1))}
            >
              {RUN_GROUP_COPY.picker.previousPage}
            </Button>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {RUN_GROUP_COPY.picker.pageSummary(page, totalPages)}
            </Typography>
            <Button
              size="small"
              variant="text"
              disabled={!hasNextPage || candidatesQuery.isFetching}
              onClick={() => setPage((current) => current + 1)}
            >
              {RUN_GROUP_COPY.picker.nextPage}
            </Button>
          </Stack>
        )}

        {atSelectionLimit && !hasPendingSubmission && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {RUN_GROUP_COPY.picker.maxLimitNotice(RUN_GROUP_MAX_ENVIRONMENTS)}
          </Typography>
        )}

        {submissionOutcome && submissionOutcome.failedRuns.length > 0 && (
          <Alert
            severity={
              submissionOutcome.startedRuns.length > 0 ? "warning" : "error"
            }
            data-testid={
              submissionOutcome.startedRuns.length > 0
                ? "run-group-partial-failure"
                : "run-group-all-failed"
            }
            action={
              submissionOutcome.firstRunUrl ? (
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => {
                    onClose?.();
                    navigate(submissionOutcome.firstRunUrl);
                  }}
                >
                  {RUN_GROUP_COPY.picker.openStartedRun}
                </Button>
              ) : undefined
            }
          >
            <Stack spacing={0.5}>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                {submissionOutcome.startedRuns.length > 0
                  ? RUN_GROUP_COPY.picker.partialFailureTitle(
                      submissionOutcome.startedRuns.length,
                      submissionOutcome.totalCount,
                    )
                  : RUN_GROUP_COPY.picker.allFailedTitle}
              </Typography>
              {submissionOutcome.failedRuns.map((failedRun) => (
                <Typography
                  key={failedRun.environmentId}
                  sx={{ typography: "s3" }}
                >
                  {RUN_GROUP_COPY.bar.failedDetail(
                    failedRun.environmentName,
                    failedRun.message,
                  )}
                </Typography>
              ))}
            </Stack>
          </Alert>
        )}

        {submitError && (
          <Alert severity="error" data-testid="run-group-submit-error">
            {submitError}
          </Alert>
        )}

        <Divider />

        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          <Typography
            data-testid={
              hasSelection
                ? "run-group-selection-summary"
                : "run-group-validation"
            }
            sx={{ typography: "s2", color: "text.secondary" }}
          >
            {hasSelection
              ? RUN_GROUP_COPY.picker.runsSummary(totalSelectedCount)
              : RUN_GROUP_COPY.picker.pickAtLeastOne}
          </Typography>

          <Stack direction="row" spacing={1}>
            <Button
              size="small"
              variant="text"
              onClick={handleClose}
              disabled={isSubmitting}
            >
              {RUN_GROUP_COPY.picker.cancel}
            </Button>
            <LoadingButton
              size="small"
              variant="contained"
              color="primary"
              loading={isSubmitting}
              disabled={isSubmitDisabled}
              onClick={handleSubmit}
              startIcon={<Iconify icon="solar:play-bold" width={14} />}
            >
              {isSubmitting
                ? RUN_GROUP_COPY.picker.submittingLabel
                : RUN_GROUP_COPY.picker.submitLabel(totalSelectedCount)}
            </LoadingButton>
          </Stack>
        </Stack>
      </Stack>
    </Box>
  );

  if (anchorEl) {
    return (
      <Popover
        open={open}
        anchorEl={anchorEl}
        onClose={handleClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            elevation: 8,
            sx: {
              width: 420,
              maxWidth: "calc(100vw - 32px)",
              mt: 0.5,
              bgcolor: "background.paper",
              backgroundImage: "none",
              backdropFilter: "none",
              WebkitBackdropFilter: "none",
              border: "1px solid",
              borderColor: "divider",
            },
          },
        }}
      >
        {pickerBody}
      </Popover>
    );
  }

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth="sm"
      fullWidth
      aria-labelledby="run-in-more-environments-title"
    >
      {pickerBody}
    </ClosableDialog>
  );
}

RunInMoreEnvironmentsDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  anchorEl: PropTypes.any,
  env: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    agentVersion: PropTypes.shape({
      id: PropTypes.string,
      version_number: PropTypes.number,
    }),
    testSubject: PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      active_version: PropTypes.string,
      active_version_id: PropTypes.string,
    }),
  }).isRequired,
  trials: PropTypes.number,
  agentVersionId: PropTypes.string,
  onGroupStarted: PropTypes.func,
};
