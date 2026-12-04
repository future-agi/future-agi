import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { LoadingButton } from "@mui/lab";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  InputAdornment,
  List,
  ListItemButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import {
  RUN_GROUP_MAX_ENVIRONMENTS,
  runGroupCandidatesKey,
  useCreateRunGroup,
} from "src/api/simulate-environments/runGroups";
import { harnessEnvToRow } from "../../helpers/harnessJobToRow";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { STATUS_META as ENV_STATUS_META } from "../../myEnvironments.constants";
import {
  RUN_GROUP_COPY,
  summarizeRunGroupCreateResponse,
} from "../runs/detail/live/runGroups.constants";

const CANDIDATE_LIST_LIMIT = 100;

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

function buildCandidateMetadata(candidate, isSameAgent) {
  const parts = [];
  if (isSameAgent) {
    parts.push(RUN_GROUP_COPY.picker.sameAgentLabel);
  }
  if (candidate.envVersion) {
    parts.push(`env ${candidate.envVersion}`);
  }
  if (typeof candidate.scenarios === "number") {
    parts.push(RUN_GROUP_COPY.picker.scenarioCount(candidate.scenarios));
  }
  return parts.join(" · ");
}

export default function RunInMoreEnvironmentsDialog({
  open,
  onClose,
  env,
  trials = 1,
  onGroupStarted,
}) {
  const navigate = useNavigate();
  const [selectedIds, setSelectedIds] = useState([]);
  const [searchQuery, setSearchQuery] = useState("");
  const [submitError, setSubmitError] = useState(null);
  const [submissionOutcome, setSubmissionOutcome] = useState(null);
  const idempotencyStateRef = useRef({ signature: null, key: null });

  const createMutation = useCreateRunGroup();

  const candidatesQuery = useQuery({
    queryKey: runGroupCandidatesKey(),
    queryFn: () => listHarnessEnvironments({ limit: CANDIDATE_LIST_LIMIT }),
    enabled: Boolean(open),
    meta: { errorHandled: true },
  });

  useEffect(() => {
    if (open) {
      setSelectedIds([]);
      setSearchQuery("");
      setSubmitError(null);
      setSubmissionOutcome(null);
      idempotencyStateRef.current = { signature: null, key: null };
    }
  }, [open, env?.id]);

  const currentAgentId = env?.testSubject?.id ?? null;

  const candidateRows = useMemo(() => {
    const rawItems = Array.isArray(candidatesQuery.data?.results)
      ? candidatesQuery.data.results
      : [];

    const mapped = rawItems
      .filter((item) => item?.id && item.id !== env?.id)
      .map((item) => {
        const row = harnessEnvToRow(item);
        const agentId = item?.agent?.id ?? null;
        return {
          ...row,
          agentId,
          isSameAgent: Boolean(currentAgentId && agentId === currentAgentId),
        };
      });

    return mapped.sort((left, right) => {
      if (left.isSameAgent !== right.isSameAgent) {
        return left.isSameAgent ? -1 : 1;
      }
      return (left.name || "").localeCompare(right.name || "");
    });
  }, [candidatesQuery.data, currentAgentId, env?.id]);

  const filteredCandidates = useMemo(() => {
    const normalizedSearch = searchQuery.trim().toLowerCase();
    if (!normalizedSearch) {
      return candidateRows;
    }
    return candidateRows.filter((candidate) =>
      (candidate.name || "").toLowerCase().includes(normalizedSearch),
    );
  }, [candidateRows, searchQuery]);

  const maxAdditionalSelections = Math.max(0, RUN_GROUP_MAX_ENVIRONMENTS - 1);
  const totalSelectedCount = 1 + selectedIds.length;
  const hasSelection = selectedIds.length > 0;
  const atSelectionLimit = selectedIds.length >= maxAdditionalSelections;
  const isSubmitting = createMutation.isPending;

  const environmentNamesById = useMemo(() => {
    const map = new Map();
    if (env?.id) {
      map.set(env.id, env.name || env.id);
    }
    for (const candidate of candidateRows) {
      map.set(candidate.id, candidate.name || candidate.id);
    }
    return map;
  }, [candidateRows, env?.id, env?.name]);

  const handleToggleEnvironment = (environmentId) => {
    if (isSubmitting) {
      return;
    }
    setSubmitError(null);
    setSubmissionOutcome(null);
    setSelectedIds((previousIds) => {
      if (previousIds.includes(environmentId)) {
        return previousIds.filter((existingId) => existingId !== environmentId);
      }
      if (previousIds.length >= maxAdditionalSelections) {
        return previousIds;
      }
      return [...previousIds, environmentId];
    });
  };

  const handleClose = () => {
    if (isSubmitting) {
      return;
    }
    onClose?.();
  };

  const resolveIdempotencyKey = (environmentIds) => {
    const signature = `${[...environmentIds].sort().join(",")}:${trials}`;
    if (
      idempotencyStateRef.current.signature === signature &&
      idempotencyStateRef.current.key
    ) {
      return idempotencyStateRef.current.key;
    }
    const nextKey = harnessIdempotencyKey();
    idempotencyStateRef.current = { signature, key: nextKey };
    return nextKey;
  };

  const handleSubmit = async () => {
    if (!hasSelection || !env?.id || isSubmitting) {
      return;
    }
    const environmentIds = [env.id, ...selectedIds];
    const idempotencyKey = resolveIdempotencyKey(environmentIds);
    setSubmitError(null);
    setSubmissionOutcome(null);

    try {
      const response = await createMutation.mutateAsync({
        payload: {
          environment_ids: environmentIds,
          trials,
        },
        idempotencyKey,
      });

      // Reset key after a completed 202 response so any later submission creates a fresh group.
      idempotencyStateRef.current = { signature: null, key: null };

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
        },
      });
    } catch (error) {
      setSubmitError(extractErrorMessage(error));
    }
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth="sm"
      fullWidth
      aria-labelledby="run-in-more-environments-title"
    >
      <DialogTitle
        id="run-in-more-environments-title"
        sx={{ pb: 0.5, typography: "m3", fontWeight: 600 }}
      >
        {RUN_GROUP_COPY.picker.title}
      </DialogTitle>
      <Typography
        sx={{ px: 3, pb: 1.5, typography: "s2", color: "text.secondary" }}
      >
        {RUN_GROUP_COPY.picker.subtitle}
      </Typography>

      <DialogContent dividers sx={{ py: 2 }}>
        <Stack spacing={1.5}>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            spacing={1}
            sx={{
              px: 1.5,
              py: 1,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              bgcolor: "background.neutral",
            }}
          >
            <Stack direction="row" alignItems="center" spacing={1} minWidth={0}>
              <Iconify
                icon="solar:layers-linear"
                width={16}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              />
              <Typography noWrap sx={{ typography: "s1", fontWeight: 600 }}>
                {env?.name}
              </Typography>
            </Stack>
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ flexShrink: 0 }}
            >
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {RUN_GROUP_COPY.picker.currentBadge}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                · {RUN_GROUP_COPY.picker.trialsSummary(trials)}
              </Typography>
            </Stack>
          </Stack>

          {candidateRows.length > 0 && (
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
                      width={16}
                      sx={{ color: "text.secondary" }}
                    />
                  </InputAdornment>
                ),
              }}
            />
          )}

          {candidatesQuery.isLoading && (
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="center"
              spacing={1}
              sx={{ py: 4 }}
            >
              <CircularProgress size={16} />
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {RUN_GROUP_COPY.picker.loading}
              </Typography>
            </Stack>
          )}

          {candidatesQuery.isError && !candidatesQuery.isLoading && (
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

          {!candidatesQuery.isLoading &&
            !candidatesQuery.isError &&
            candidateRows.length === 0 && (
              <Box
                sx={{
                  py: 3,
                  px: 2,
                  textAlign: "center",
                  border: "1px dashed",
                  borderColor: "divider",
                  borderRadius: "8px",
                }}
              >
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {RUN_GROUP_COPY.picker.emptyList}
                </Typography>
              </Box>
            )}

          {!candidatesQuery.isLoading &&
            !candidatesQuery.isError &&
            candidateRows.length > 0 &&
            filteredCandidates.length === 0 && (
              <Box
                sx={{
                  py: 3,
                  px: 2,
                  textAlign: "center",
                  border: "1px dashed",
                  borderColor: "divider",
                  borderRadius: "8px",
                }}
              >
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {RUN_GROUP_COPY.picker.emptySearch}
                </Typography>
              </Box>
            )}

          {!candidatesQuery.isLoading &&
            !candidatesQuery.isError &&
            filteredCandidates.length > 0 && (
              <List
                disablePadding
                aria-label={RUN_GROUP_COPY.picker.title}
                sx={{
                  maxHeight: 280,
                  overflowY: "auto",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                }}
              >
                {filteredCandidates.map((candidate, index) => {
                  const isSelected = selectedIds.includes(candidate.id);
                  const isDisabledByLimit = !isSelected && atSelectionLimit;
                  const metadata = buildCandidateMetadata(
                    candidate,
                    candidate.isSameAgent,
                  );

                  return (
                    <ListItemButton
                      key={candidate.id}
                      dense
                      selected={isSelected}
                      disabled={isDisabledByLimit || isSubmitting}
                      onClick={() => handleToggleEnvironment(candidate.id)}
                      sx={{
                        py: 1,
                        px: 1.5,
                        borderBottom:
                          index < filteredCandidates.length - 1
                            ? "1px solid"
                            : "none",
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
                        disabled={isDisabledByLimit || isSubmitting}
                        tabIndex={-1}
                        disableRipple
                        inputProps={{ "aria-label": candidate.name }}
                      />
                      <Stack
                        direction="row"
                        alignItems="center"
                        justifyContent="space-between"
                        spacing={1.5}
                        sx={{ flex: 1, minWidth: 0 }}
                      >
                        <Box minWidth={0}>
                          <Typography
                            noWrap
                            sx={{
                              typography: "s1",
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

          {atSelectionLimit && (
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
        </Stack>
      </DialogContent>

      <DialogActions
        sx={{
          px: 2.5,
          py: 1.5,
          justifyContent: "space-between",
          alignItems: "center",
        }}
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
            variant="outlined"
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
            disabled={!hasSelection || isSubmitting}
            onClick={handleSubmit}
            startIcon={<Iconify icon="solar:play-bold" width={14} />}
          >
            {isSubmitting
              ? RUN_GROUP_COPY.picker.submittingLabel
              : RUN_GROUP_COPY.picker.submitLabel(totalSelectedCount)}
          </LoadingButton>
        </Stack>
      </DialogActions>
    </ClosableDialog>
  );
}

RunInMoreEnvironmentsDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  env: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    testSubject: PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
    }),
  }).isRequired,
  trials: PropTypes.number,
  onGroupStarted: PropTypes.func,
};
