import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  benchmarkImportKey,
  invalidateBenchmarkLockQueries,
  isBenchmarkLockRunning,
  isBenchmarkParityRunning,
  useApplyBenchmarkParityFix,
  useBenchmarkImport,
  useCreateBenchmarkImport,
  useLockBenchmarkImport,
  usePublicBenchmarks,
  useRunBenchmarkParityCheck,
} from "src/api/harness/publicBenchmarks";
import { BENCHMARK_COPY, IMPORT_STEPS } from "./benchmarkCopy";
import ChooseStep from "./ChooseStep";
import VersionTasksStep from "./VersionTasksStep";
import ParityCheckStep from "./ParityCheckStep";
import LockReleaseStep from "./LockReleaseStep";
import SideDrawer from "../components/SideDrawer";

const EMPTY_BENCHMARKS = [];
const MAX_BENCHMARK_POLL_MS = 15 * 60 * 1000;
const MAX_BENCHMARK_POLL_ATTEMPTS = 200;

function initialFormFor(benchmark, initialRevision) {
  const rev =
    initialRevision ||
    benchmark?.defaultRevision ||
    benchmark?.latestRevision ||
    "";
  const presets = benchmark?.subsetPresets || [];
  const defaultSubset =
    presets[0]?.size ||
    Math.min(20, Math.max(1, (benchmark?.upstreamTotalTasks || 20) - 1));
  return {
    revision: rev,
    repeats: benchmark?.defaultRepeats || 1,
    taskSelectionMode: "all",
    subsetSizeInput: String(defaultSubset),
    selectedTaskIds: [],
    environmentName: benchmark?.name || "",
  };
}

const DRAWER_WIDTH = { xs: "100%", sm: 760 };
const CHECK_STEP = 2;

/**
 * 3-step Public Benchmark Import drawer:
 *   1 Choose -> 2 Version and tasks -> 3 Check and lock
 *
 * The parity check and the lock share step 3: once parity matches, the Lock
 * section (environment name and the frozen spec) appears under the check and
 * the footer's primary action becomes Lock release.
 *
 * Built on the shared right-side SideDrawer, like Build environment. Closing
 * after you've started (a click outside, Escape, the X or Cancel) asks before
 * discarding the import, so a stray click doesn't lose your progress.
 *
 * Also opened from the Versions upstream update row with
 * `initialBenchmarkId`, `initialRevision`, and `supersedesEnvironmentId`.
 */
function ImportBenchmarkDialogContent({
  open,
  onClose,
  initialBenchmarkId = null,
  initialImportId = null,
  initialRevision = null,
  supersedesEnvironmentId = null,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const catalogQuery = usePublicBenchmarks({ enabled: open });
  const benchmarks = catalogQuery.data ?? EMPTY_BENCHMARKS;

  const createImport = useCreateBenchmarkImport();
  const runParity = useRunBenchmarkParityCheck();
  const applyFix = useApplyBenchmarkParityFix();
  const lockImport = useLockBenchmarkImport();

  const [stepIndex, setStepIndex] = useState(0);
  const [selectedBenchmarkId, setSelectedBenchmarkId] = useState(null);
  const [form, setForm] = useState(() => initialFormFor(null, null));
  const [importDetail, setImportDetail] = useState(null);
  const [stepError, setStepError] = useState(null);
  const [pollError, setPollError] = useState(null);
  const [pollTimedOut, setPollTimedOut] = useState(false);
  const [initializedForOpen, setInitializedForOpen] = useState(false);
  // Something the person would lose by closing: a benchmark picked, a form
  // field changed, or an import created on the server.
  const [touched, setTouched] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  // Errors after Lock release belong to the Lock section, not the check.
  const [lockAttempted, setLockAttempted] = useState(false);

  const lockedNavigatedRef = useRef(false);
  const lastProcessedUpdatedAtRef = useRef(0);
  const pollStartedAtRef = useRef(null);
  const pollCountRef = useRef(0);

  const resumeImportId = initializedForOpen ? null : initialImportId;
  const activeImportId = importDetail?.id || resumeImportId || null;
  const needsResumeHydration =
    open && Boolean(resumeImportId) && !importDetail && !pollError;
  const isServerParityRunning = isBenchmarkParityRunning(importDetail);
  const isServerLockRunning = isBenchmarkLockRunning(importDetail);
  const serverJobActive = isServerParityRunning || isServerLockRunning;
  const pollingActive =
    open &&
    Boolean(activeImportId) &&
    serverJobActive &&
    !pollError &&
    !pollTimedOut;

  const polledImportQuery = useBenchmarkImport(activeImportId, {
    enabled: needsResumeHydration || pollingActive,
    polling: pollingActive,
  });

  // Single consolidation point: reset state when closed, or pre-select when
  // opened from the catalogue / an upstream update row once the catalog loads.
  // When `initialImportId` is provided, hydration is driven by the fetched import.
  useEffect(() => {
    if (!open) {
      lockedNavigatedRef.current = false;
      lastProcessedUpdatedAtRef.current = 0;
      pollStartedAtRef.current = null;
      pollCountRef.current = 0;
      setInitializedForOpen(false);
      setStepIndex(0);
      setSelectedBenchmarkId(null);
      setImportDetail(null);
      setStepError(null);
      setPollError(null);
      setPollTimedOut(false);
      setTouched(false);
      setConfirmDiscard(false);
      setLockAttempted(false);
      return;
    }
    if (initializedForOpen) return;
    if (initialImportId) {
      return;
    }
    if (!initialBenchmarkId) {
      setInitializedForOpen(true);
      return;
    }
    const matched = benchmarks.find((entry) => entry.id === initialBenchmarkId);
    if (!matched) return;
    setSelectedBenchmarkId(matched.id);
    setForm(initialFormFor(matched, initialRevision));
    setStepIndex(1);
    setInitializedForOpen(true);
  }, [
    open,
    initializedForOpen,
    initialBenchmarkId,
    initialImportId,
    initialRevision,
    benchmarks,
  ]);

  const polledImport = polledImportQuery.data;
  const polledUpdatedAt = polledImportQuery.dataUpdatedAt;
  useEffect(() => {
    if (
      !open ||
      !polledImport ||
      !polledUpdatedAt ||
      polledImport.id !== activeImportId ||
      polledUpdatedAt === lastProcessedUpdatedAtRef.current
    ) {
      return;
    }
    lastProcessedUpdatedAtRef.current = polledUpdatedAt;
    const isInitialResume = Boolean(initialImportId && !initializedForOpen);
    setImportDetail(polledImport);

    if (isInitialResume) {
      const targetBenchmarkId =
        polledImport.benchmarkId || initialBenchmarkId || null;
      if (targetBenchmarkId) {
        setSelectedBenchmarkId(targetBenchmarkId);
      }
      setForm((current) => ({
        ...current,
        revision: polledImport.upstreamRevision || current.revision,
        repeats: polledImport.repeats ?? current.repeats,
        taskSelectionMode:
          polledImport.taskSelectionMode || current.taskSelectionMode,
        selectedTaskIds:
          Array.isArray(polledImport.selectedTaskIds) &&
          polledImport.selectedTaskIds.length > 0
            ? polledImport.selectedTaskIds
            : current.selectedTaskIds,
        environmentName:
          polledImport.name ||
          polledImport.benchmarkName ||
          current.environmentName,
      }));
      setStepIndex(polledImport.status === "configured" ? 1 : CHECK_STEP);
      setInitializedForOpen(true);
    } else {
      setForm((current) =>
        !current.environmentName && polledImport.benchmarkName
          ? { ...current, environmentName: polledImport.benchmarkName }
          : current,
      );
    }

    if (polledImport.status === "locked") {
      if (!lockedNavigatedRef.current) {
        lockedNavigatedRef.current = true;
        invalidateBenchmarkLockQueries(
          queryClient,
          polledImport,
          supersedesEnvironmentId,
        );
        onClose();
        if (polledImport.environmentId) {
          navigate(
            paths.dashboard.simulate.environments.detail(
              polledImport.environmentId,
            ),
          );
        }
      }
      return;
    }

    if (
      isBenchmarkParityRunning(polledImport) ||
      isBenchmarkLockRunning(polledImport)
    ) {
      pollCountRef.current += 1;
      const startedAt = pollStartedAtRef.current ?? Date.now();
      pollStartedAtRef.current = startedAt;
      const elapsedMs = Date.now() - startedAt;
      if (
        pollCountRef.current >= MAX_BENCHMARK_POLL_ATTEMPTS ||
        elapsedMs >= MAX_BENCHMARK_POLL_MS
      ) {
        setPollTimedOut(true);
        setStepError(BENCHMARK_COPY.pollTimeout);
      }
    } else {
      pollCountRef.current = 0;
      pollStartedAtRef.current = null;
      setStepError(null);
    }
  }, [
    open,
    polledImport,
    polledUpdatedAt,
    activeImportId,
    initialImportId,
    initialBenchmarkId,
    initializedForOpen,
    queryClient,
    supersedesEnvironmentId,
    onClose,
    navigate,
  ]);

  useEffect(() => {
    if (!open || !polledImportQuery.isError || !polledImportQuery.error) return;
    const message = errorMessage(polledImportQuery.error);
    setPollError(message);
    setStepError(message);
  }, [open, polledImportQuery.isError, polledImportQuery.error]);

  const syncImportFromMutation = (nextDetail) => {
    lastProcessedUpdatedAtRef.current = 0;
    setPollError(null);
    setPollTimedOut(false);
    if (
      nextDetail?.id &&
      (isBenchmarkParityRunning(nextDetail) ||
        isBenchmarkLockRunning(nextDetail))
    ) {
      pollStartedAtRef.current = Date.now();
      pollCountRef.current = 0;
      queryClient.removeQueries({
        queryKey: benchmarkImportKey(nextDetail.id),
      });
    } else {
      pollStartedAtRef.current = null;
      pollCountRef.current = 0;
    }
    setImportDetail(nextDetail);
  };

  const handleRetryPoll = () => {
    lastProcessedUpdatedAtRef.current = 0;
    pollStartedAtRef.current = Date.now();
    pollCountRef.current = 0;
    setPollError(null);
    setPollTimedOut(false);
    setStepError(null);
    if (activeImportId) {
      queryClient.removeQueries({
        queryKey: benchmarkImportKey(activeImportId),
      });
    }
  };

  const selectedBenchmark =
    benchmarks.find((entry) => entry.id === selectedBenchmarkId) || null;
  const isUpstreamUpdate = Boolean(supersedesEnvironmentId);

  const handleSelectBenchmark = (entry) => {
    setTouched(true);
    setSelectedBenchmarkId(entry.id);
    setForm(initialFormFor(entry, null));
    setImportDetail(null);
    setStepError(null);
    setPollError(null);
    setPollTimedOut(false);
  };

  const updateForm = (patch) => {
    setTouched(true);
    setForm((current) => ({ ...current, ...patch }));
    if (
      "revision" in patch ||
      "repeats" in patch ||
      "taskSelectionMode" in patch ||
      "subsetSizeInput" in patch ||
      "selectedTaskIds" in patch
    ) {
      setImportDetail(null);
      setLockAttempted(false);
      setPollError(null);
      setPollTimedOut(false);
    }
    setStepError(null);
  };

  const handleStartCheck = async () => {
    if (!selectedBenchmark || !form.revision) {
      setStepError("Choose an upstream revision before running the check.");
      return;
    }
    setStepError(null);
    setTouched(true);
    setLockAttempted(false);
    const maxSubset = Math.max(
      1,
      (selectedBenchmark.upstreamTotalTasks || 2) - 1,
    );
    const parsedSubset = Number.parseInt(form.subsetSizeInput, 10);
    const clampedSubset = Number.isFinite(parsedSubset)
      ? Math.min(maxSubset, Math.max(1, parsedSubset))
      : selectedBenchmark.subsetPresets?.[0]?.size || Math.min(20, maxSubset);

    const payload = {
      benchmark_id: selectedBenchmark.id,
      upstream_revision: form.revision,
      task_selection_mode: form.taskSelectionMode,
      repeats: form.repeats,
      ...(form.taskSelectionMode === "subset"
        ? form.selectedTaskIds.length > 0
          ? { selected_task_ids: form.selectedTaskIds }
          : { subset_size: clampedSubset }
        : {}),
      ...(supersedesEnvironmentId
        ? { supersedes_environment_id: supersedesEnvironmentId }
        : {}),
    };

    try {
      const created = await createImport.mutateAsync(payload);
      syncImportFromMutation(created);
      setStepIndex(2);
      const checked = await runParity.mutateAsync(created.id);
      syncImportFromMutation(checked);
      if (!form.environmentName && checked?.benchmarkName) {
        setForm((current) => ({
          ...current,
          environmentName: checked.benchmarkName,
        }));
      }
    } catch (error) {
      setStepError(errorMessage(error));
    }
  };

  const handleRerunCheck = async () => {
    if (!importDetail?.id) return;
    setStepError(null);
    try {
      const checked = await runParity.mutateAsync(importDetail.id);
      syncImportFromMutation(checked);
    } catch (error) {
      setStepError(errorMessage(error));
    }
  };

  const handleApplyFix = async (action) => {
    if (!importDetail?.id) return;
    setStepError(null);
    try {
      const fixed = await applyFix.mutateAsync({
        id: importDetail.id,
        action,
      });
      syncImportFromMutation(fixed);
    } catch (error) {
      setStepError(errorMessage(error));
    }
  };

  const handleLockRelease = async () => {
    if (!importDetail?.id) return;
    setStepError(null);
    setLockAttempted(true);
    try {
      const locked = await lockImport.mutateAsync({
        id: importDetail.id,
        name: form.environmentName.trim() || undefined,
        supersedesEnvironmentId,
      });
      syncImportFromMutation(locked);
      if (locked?.status === "locked") {
        if (!lockedNavigatedRef.current) {
          lockedNavigatedRef.current = true;
          onClose();
          if (locked?.environmentId) {
            navigate(
              paths.dashboard.simulate.environments.detail(
                locked.environmentId,
              ),
            );
          }
        }
      }
    } catch (error) {
      setStepError(errorMessage(error));
    }
  };

  const mutationPending =
    createImport.isPending ||
    runParity.isPending ||
    applyFix.isPending ||
    lockImport.isPending;
  const parityPolling = isServerParityRunning && pollingActive;
  const lockPolling = isServerLockRunning && pollingActive;
  const parityRunning =
    createImport.isPending ||
    runParity.isPending ||
    applyFix.isPending ||
    parityPolling;
  const lockRunning = lockImport.isPending || lockPolling;
  const busy = parityRunning || lockRunning;
  const hasPollInterruption = Boolean(pollError || pollTimedOut);

  const parityMatched = Boolean(importDetail?.parity?.isMatched);
  // Prevent switching benchmarks during an upstream update import.
  const canGoBack = stepIndex > 0 && !(isUpstreamUpdate && stepIndex === 1);

  const handleBack = () => {
    if (lockRunning) return;
    setStepError(null);
    setStepIndex((current) => Math.max(0, current - 1));
  };

  // Only unsaved picks need a guard: once the import exists it is saved on
  // the server, so closing loses nothing and closes straight away.
  const dirty = touched && !importDetail;
  // Every close (a click outside, Escape, the X, Cancel) comes through here.
  const requestClose = () => {
    if (dirty) {
      setConfirmDiscard(true);
      return;
    }
    if (busy) {
      enqueueSnackbar(BENCHMARK_COPY.backgroundProgressToast, {
        variant: "info",
      });
    }
    onClose();
  };
  const discard = () => {
    setConfirmDiscard(false);
    onClose();
  };

  let primaryLabel = "Continue";
  let primaryValid = false;
  let handlePrimary = () => {};

  if (stepIndex === 0) {
    primaryLabel = "Continue";
    primaryValid = Boolean(selectedBenchmark);
    handlePrimary = () => {
      setStepError(null);
      setStepIndex(1);
    };
  } else if (stepIndex === 1) {
    primaryLabel = parityRunning ? "Checking…" : "Continue to check";
    primaryValid = Boolean(form.revision) && !busy;
    handlePrimary = handleStartCheck;
  } else {
    primaryLabel = parityRunning
      ? "Checking…"
      : lockRunning
        ? "Sealing…"
        : "Lock release";
    primaryValid =
      parityMatched && !busy && !(isServerLockRunning && hasPollInterruption);
    handlePrimary = handleLockRelease;
  }

  return (
    <SideDrawer
      open={open}
      onClose={requestClose}
      width={DRAWER_WIDTH}
      hideClose
    >
      <Box
        role="dialog"
        aria-labelledby="import-benchmark-title"
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          minHeight: 0,
        }}
      >
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography
              id="import-benchmark-title"
              component="h2"
              sx={{ typography: "m1", fontWeight: 600 }}
            >
              {BENCHMARK_COPY.dialogTitle}
            </Typography>
            <Typography
              sx={{ typography: "s2", color: "text.secondary", mt: 0.25 }}
            >
              {BENCHMARK_COPY.dialogSubtitle}
            </Typography>
          </Box>
          <IconButton
            aria-label="Close"
            size="small"
            onClick={requestClose}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>

        <Stack
          direction="row"
          spacing={1}
          flexWrap="wrap"
          useFlexGap
          sx={{
            px: 2.5,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
          aria-label="Import benchmark steps"
        >
          {IMPORT_STEPS.map((step, index) => {
            const active = index === stepIndex;
            const completed = index < stepIndex;
            return (
              <Stack
                key={step.key}
                direction="row"
                alignItems="center"
                spacing={0.75}
                sx={{ mr: 1.5 }}
              >
                <Box
                  sx={{
                    width: 20,
                    height: 20,
                    borderRadius: "50%",
                    display: "grid",
                    placeItems: "center",
                    typography: "s3",
                    fontWeight: 600,
                    bgcolor: active
                      ? "primary.main"
                      : completed
                        ? "status.success.bg"
                        : "action.hover",
                    color: active
                      ? "primary.contrastText"
                      : completed
                        ? "status.success.fg"
                        : "text.tertiary",
                  }}
                >
                  {completed ? (
                    <Iconify icon="solar:check-read-linear" width={11} />
                  ) : (
                    step.number
                  )}
                </Box>
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: active ? 600 : 400,
                    color: active
                      ? "text.primary"
                      : completed
                        ? "text.secondary"
                        : "text.tertiary",
                  }}
                >
                  {step.label}
                </Typography>
              </Stack>
            );
          })}
        </Stack>

        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2.5, py: 2 }}>
          {needsResumeHydration ? (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.25}
              role="status"
              data-testid="import-resume-loading"
              sx={{ py: 3 }}
            >
              <CircularProgress size={16} />
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {BENCHMARK_COPY.resumingImport}
              </Typography>
            </Stack>
          ) : initialImportId && !importDetail && pollError ? (
            <Alert severity="error" data-testid="import-resume-error">
              {pollError}
            </Alert>
          ) : (
            <>
              {stepIndex === 0 && (
                <ChooseStep
                  benchmarks={benchmarks}
                  isLoading={catalogQuery.isLoading}
                  error={catalogQuery.error}
                  onRetry={catalogQuery.refetch}
                  selectedId={selectedBenchmarkId}
                  onSelect={handleSelectBenchmark}
                />
              )}

              {stepIndex === 1 && selectedBenchmark && (
                <VersionTasksStep
                  benchmark={selectedBenchmark}
                  revision={form.revision}
                  repeats={form.repeats}
                  taskSelectionMode={form.taskSelectionMode}
                  subsetSizeInput={form.subsetSizeInput}
                  selectedTaskIds={form.selectedTaskIds}
                  isUpstreamUpdate={isUpstreamUpdate}
                  onChange={updateForm}
                  error={stepError}
                />
              )}

              {stepIndex === CHECK_STEP && (
                <ParityCheckStep
                  importDetail={importDetail}
                  benchmark={selectedBenchmark}
                  checking={parityRunning}
                  fixing={applyFix.isPending || lockRunning}
                  error={lockAttempted ? null : stepError}
                  onRerunCheck={handleRerunCheck}
                  onRetryPoll={
                    isServerParityRunning && hasPollInterruption
                      ? handleRetryPoll
                      : null
                  }
                  onApplyFix={handleApplyFix}
                >
                  {parityMatched && !parityRunning && importDetail && (
                    <LockReleaseStep
                      embedded
                      importDetail={importDetail}
                      benchmark={selectedBenchmark}
                      environmentName={form.environmentName}
                      onNameChange={(value) =>
                        updateForm({ environmentName: value })
                      }
                      error={lockAttempted ? stepError : null}
                      locking={lockRunning}
                      onRetryPoll={
                        isServerLockRunning && hasPollInterruption
                          ? handleRetryPoll
                          : null
                      }
                    />
                  )}
                </ParityCheckStep>
              )}
            </>
          )}
        </Box>

        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={canGoBack ? handleBack : requestClose}
            disabled={canGoBack && lockRunning}
          >
            {canGoBack ? "Back" : "Cancel"}
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={handlePrimary}
            disabled={!primaryValid || mutationPending}
            startIcon={
              stepIndex === CHECK_STEP ? (
                <Iconify icon="solar:lock-keyhole-linear" width={13} />
              ) : undefined
            }
          >
            {primaryLabel}
          </Button>
        </Stack>
      </Box>

      <ConfirmDialog
        open={confirmDiscard}
        onClose={() => setConfirmDiscard(false)}
        title={BENCHMARK_COPY.discardTitle}
        content={
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {BENCHMARK_COPY.discardBody}
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={discard}
          >
            {BENCHMARK_COPY.discardConfirm}
          </Button>
        }
      />
    </SideDrawer>
  );
}

ImportBenchmarkDialogContent.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialBenchmarkId: PropTypes.string,
  initialImportId: PropTypes.string,
  initialRevision: PropTypes.string,
  supersedesEnvironmentId: PropTypes.string,
};

export default function ImportBenchmarkDialog({ open, ...props }) {
  if (!open) return null;
  return <ImportBenchmarkDialogContent open={open} {...props} />;
}

ImportBenchmarkDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialBenchmarkId: PropTypes.string,
  initialImportId: PropTypes.string,
  initialRevision: PropTypes.string,
  supersedesEnvironmentId: PropTypes.string,
};
