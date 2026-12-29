import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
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
// Changing one of these needs another check; the environment name does not.
const CHECKED_FIELDS = [
  "revision",
  "repeats",
  "taskSelectionMode",
  "subsetSizeInput",
  "selectedTaskIds",
];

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
  onClose,
  initialBenchmarkId = null,
  initialRevision = null,
  supersedesEnvironmentId = null,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const catalogQuery = usePublicBenchmarks();
  const benchmarks = catalogQuery.data ?? EMPTY_BENCHMARKS;

  const createImport = useCreateBenchmarkImport();
  const runParity = useRunBenchmarkParityCheck();
  const applyFix = useApplyBenchmarkParityFix();
  const lockImport = useLockBenchmarkImport();

  // Null until the person moves: opened from an upstream update row, the
  // dialog starts on step 2 once the catalog names that benchmark.
  const [step, setStep] = useState(null);
  const [pickedId, setPickedId] = useState(null);
  // Null until something is picked, changed or checked, so it also says
  // whether closing would lose anything.
  const [edited, setEdited] = useState(null);
  const [importDetail, setImportDetail] = useState(null);
  const [stepError, setStepError] = useState(null);
  // A failed or timed-out poll waits for Retry.
  const [pollStopped, setPollStopped] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  // Errors after Lock release belong to the Lock section, not the check.
  const [lockAttempted, setLockAttempted] = useState(false);

  const selectedBenchmark =
    benchmarks.find((entry) => entry.id === (pickedId ?? initialBenchmarkId)) ||
    null;
  const stepIndex = step ?? (pickedId === null && selectedBenchmark ? 1 : 0);
  const form = edited ?? initialFormFor(selectedBenchmark, initialRevision);

  const lockedNavigatedRef = useRef(false);
  const lastProcessedUpdatedAtRef = useRef(0);
  const pollStartedAtRef = useRef(null);
  const pollCountRef = useRef(0);

  const activeImportId = importDetail?.id || null;
  const isServerParityRunning = isBenchmarkParityRunning(importDetail);
  const isServerLockRunning = isBenchmarkLockRunning(importDetail);
  const serverJobActive = isServerParityRunning || isServerLockRunning;
  const pollingActive =
    Boolean(activeImportId) && serverJobActive && !pollStopped;

  const polledImportQuery = useBenchmarkImport(activeImportId, {
    enabled: pollingActive,
    polling: pollingActive,
  });

  const nameFromImport = (detail) => {
    if (!detail?.benchmarkName) return;
    setEdited((current) =>
      current && !current.environmentName
        ? { ...current, environmentName: detail.benchmarkName }
        : current,
    );
  };

  const polledImport = polledImportQuery.data;
  const polledUpdatedAt = polledImportQuery.dataUpdatedAt;
  useEffect(() => {
    if (
      !polledImport ||
      !polledUpdatedAt ||
      polledImport.id !== activeImportId ||
      polledUpdatedAt === lastProcessedUpdatedAtRef.current
    ) {
      return;
    }
    lastProcessedUpdatedAtRef.current = polledUpdatedAt;
    setImportDetail(polledImport);
    nameFromImport(polledImport);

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
        setPollStopped(true);
        setStepError(BENCHMARK_COPY.pollTimeout);
      }
    } else {
      pollCountRef.current = 0;
      pollStartedAtRef.current = null;
      setStepError(null);
    }
  }, [
    polledImport,
    polledUpdatedAt,
    activeImportId,
    queryClient,
    supersedesEnvironmentId,
    onClose,
    navigate,
  ]);

  useEffect(() => {
    if (!polledImportQuery.isError || !polledImportQuery.error) return;
    setPollStopped(true);
    setStepError(errorMessage(polledImportQuery.error));
  }, [polledImportQuery.isError, polledImportQuery.error]);

  const syncImportFromMutation = (nextDetail) => {
    lastProcessedUpdatedAtRef.current = 0;
    setPollStopped(false);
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
    setPollStopped(false);
    setStepError(null);
    if (activeImportId) {
      queryClient.removeQueries({
        queryKey: benchmarkImportKey(activeImportId),
      });
    }
  };

  const isUpstreamUpdate = Boolean(supersedesEnvironmentId);

  const showError = (error) => setStepError(errorMessage(error));

  // The check no longer matches what is picked: forget it, and drop the answer
  // of any request still running for it.
  const dropCheck = () => {
    createImport.reset();
    runParity.reset();
    applyFix.reset();
    setImportDetail(null);
    setLockAttempted(false);
    setPollStopped(false);
  };

  const handleSelectBenchmark = (entry) => {
    dropCheck();
    setPickedId(entry.id);
    setEdited(initialFormFor(entry, null));
    setStepError(null);
  };

  const updateForm = (patch) => {
    setEdited((current) => ({ ...(current ?? form), ...patch }));
    if (
      CHECKED_FIELDS.some(
        (field) => field in patch && patch[field] !== form[field],
      )
    ) {
      dropCheck();
    }
    setStepError(null);
  };

  const handleStartCheck = () => {
    if (!selectedBenchmark || !form.revision) {
      setStepError("Choose an upstream revision before running the check.");
      return;
    }
    setStepError(null);
    setEdited(form);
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

    createImport.mutate(payload, {
      onSuccess: (created) => {
        syncImportFromMutation(created);
        setStep(CHECK_STEP);
        runParity.mutate(created.id, {
          onSuccess: (checked) => {
            syncImportFromMutation(checked);
            nameFromImport(checked);
          },
          onError: showError,
        });
      },
      onError: showError,
    });
  };

  const handleRerunCheck = () => {
    if (!importDetail?.id) return;
    setStepError(null);
    runParity.mutate(importDetail.id, {
      onSuccess: syncImportFromMutation,
      onError: showError,
    });
  };

  const handleApplyFix = (action) => {
    if (!importDetail?.id) return;
    setStepError(null);
    applyFix.mutate(
      { id: importDetail.id, action },
      { onSuccess: syncImportFromMutation, onError: showError },
    );
  };

  const handleLockRelease = () => {
    if (!importDetail?.id) return;
    setStepError(null);
    setLockAttempted(true);
    lockImport.mutate(
      {
        id: importDetail.id,
        name: form.environmentName.trim() || undefined,
        supersedesEnvironmentId,
      },
      {
        onSuccess: (locked) => {
          syncImportFromMutation(locked);
          if (locked?.status !== "locked" || lockedNavigatedRef.current) return;
          lockedNavigatedRef.current = true;
          onClose();
          if (locked.environmentId) {
            navigate(
              paths.dashboard.simulate.environments.detail(
                locked.environmentId,
              ),
            );
          }
        },
        onError: showError,
      },
    );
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

  const parityMatched = Boolean(importDetail?.parity?.isMatched);
  // Prevent switching benchmarks during an upstream update import.
  const canGoBack = stepIndex > 0 && !(isUpstreamUpdate && stepIndex === 1);

  const handleBack = () => {
    if (lockRunning) return;
    setStepError(null);
    setStep(Math.max(0, stepIndex - 1));
  };

  // Only unsaved picks need a guard: once the import exists it is saved on
  // the server, so closing loses nothing and closes straight away.
  const dirty = edited !== null && !importDetail;
  // Every close (a click outside, Escape, the X, Cancel) comes through here.
  const requestClose = () => {
    if (dirty) setConfirmDiscard(true);
    else onClose();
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
      setStep(1);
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
      parityMatched && !busy && !(isServerLockRunning && pollStopped);
    handlePrimary = handleLockRelease;
  }

  return (
    <SideDrawer open onClose={requestClose} width={DRAWER_WIDTH} hideClose>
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
          {stepIndex === 0 && (
            <ChooseStep
              benchmarks={benchmarks}
              isLoading={catalogQuery.isLoading}
              error={catalogQuery.error}
              onRetry={catalogQuery.refetch}
              selectedId={selectedBenchmark?.id ?? null}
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
                isServerParityRunning && pollStopped ? handleRetryPoll : null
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
                    isServerLockRunning && pollStopped ? handleRetryPoll : null
                  }
                />
              )}
            </ParityCheckStep>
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
  onClose: PropTypes.func.isRequired,
  initialBenchmarkId: PropTypes.string,
  initialRevision: PropTypes.string,
  supersedesEnvironmentId: PropTypes.string,
};

export default function ImportBenchmarkDialog({ open, ...props }) {
  if (!open) return null;
  return <ImportBenchmarkDialogContent {...props} />;
}

ImportBenchmarkDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialBenchmarkId: PropTypes.string,
  initialRevision: PropTypes.string,
  supersedesEnvironmentId: PropTypes.string,
};
