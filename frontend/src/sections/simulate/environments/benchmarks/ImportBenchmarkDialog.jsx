import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  useApplyBenchmarkParityFix,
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

const EMPTY_BENCHMARKS = [];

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

/**
 * 4-step Public Benchmark Import dialog (Screens 2–6):
 *   1 Choose -> 2 Version and tasks -> 3 Check -> 4 Lock
 *
 * Built on shared ModalWrapper to satisfy Design System modal chrome.
 * Also opened from Screen 7's Versions upstream update row with
 * `initialBenchmarkId`, `initialRevision`, and `supersedesEnvironmentId`.
 */
export default function ImportBenchmarkDialog({
  open,
  onClose,
  initialBenchmarkId = null,
  initialRevision = null,
  supersedesEnvironmentId = null,
}) {
  const navigate = useNavigate();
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
  const [initializedForOpen, setInitializedForOpen] = useState(false);

  // Single consolidation point: reset state when closed, or pre-select when
  // opened from an upstream update row once the catalog loads.
  useEffect(() => {
    if (!open) {
      setInitializedForOpen(false);
      setStepIndex(0);
      setSelectedBenchmarkId(null);
      setImportDetail(null);
      setStepError(null);
      return;
    }
    if (initializedForOpen) return;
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
    initialRevision,
    benchmarks,
  ]);

  const selectedBenchmark =
    benchmarks.find((entry) => entry.id === selectedBenchmarkId) || null;
  const isUpstreamUpdate = Boolean(supersedesEnvironmentId);

  const handleSelectBenchmark = (entry) => {
    setSelectedBenchmarkId(entry.id);
    setForm(initialFormFor(entry, null));
    setImportDetail(null);
    setStepError(null);
  };

  const updateForm = (patch) => {
    setForm((current) => ({ ...current, ...patch }));
    if (
      "revision" in patch ||
      "repeats" in patch ||
      "taskSelectionMode" in patch ||
      "subsetSizeInput" in patch ||
      "selectedTaskIds" in patch
    ) {
      setImportDetail(null);
    }
    setStepError(null);
  };

  const handleStartCheck = async () => {
    if (!selectedBenchmark || !form.revision) {
      setStepError("Choose an upstream revision before running the check.");
      return;
    }
    setStepError(null);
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
      setImportDetail(created);
      setStepIndex(2);
      const checked = await runParity.mutateAsync(created.id);
      setImportDetail(checked);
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
      setImportDetail(checked);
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
      setImportDetail(fixed);
    } catch (error) {
      setStepError(errorMessage(error));
    }
  };

  const handleLockRelease = async () => {
    if (!importDetail?.id) return;
    setStepError(null);
    try {
      const locked = await lockImport.mutateAsync({
        id: importDetail.id,
        name: form.environmentName.trim() || undefined,
        supersedesEnvironmentId,
      });
      onClose();
      if (locked?.environmentId) {
        navigate(
          paths.dashboard.simulate.environments.detail(locked.environmentId),
        );
      }
    } catch (error) {
      setStepError(errorMessage(error));
    }
  };

  const busy =
    createImport.isPending ||
    runParity.isPending ||
    applyFix.isPending ||
    lockImport.isPending;

  const parityMatched = Boolean(importDetail?.parity?.isMatched);
  // Prevent switching benchmarks during an upstream update import.
  const canGoBack = stepIndex > 0 && !(isUpstreamUpdate && stepIndex === 1);

  const handleBack = () => {
    setStepError(null);
    setStepIndex((current) => Math.max(0, current - 1));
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
    primaryLabel =
      createImport.isPending || runParity.isPending
        ? "Checking…"
        : "Continue to check";
    primaryValid = Boolean(form.revision) && !busy;
    handlePrimary = handleStartCheck;
  } else if (stepIndex === 2) {
    primaryLabel = "Continue to lock";
    primaryValid = parityMatched && !busy;
    handlePrimary = () => {
      setStepError(null);
      setStepIndex(3);
    };
  } else {
    primaryLabel = lockImport.isPending ? "Locking…" : "Lock release";
    primaryValid = parityMatched && !lockImport.isPending;
    handlePrimary = handleLockRelease;
  }

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      title={BENCHMARK_COPY.dialogTitle}
      subTitle={BENCHMARK_COPY.dialogSubtitle}
      modalWidth="760px"
      paperSx={{
        maxWidth: "calc(100vw - 32px)",
        maxHeight: "calc(100vh - 64px)",
      }}
      isLoading={busy}
      isValid={primaryValid}
      actionBtnTitle={primaryLabel}
      onSubmit={handlePrimary}
      cancelBtnTitle={canGoBack ? "Back" : "Cancel"}
      onCancelBtn={canGoBack ? handleBack : onClose}
      actionBtnProps={
        stepIndex === 3
          ? {
              startIcon: (
                <Iconify icon="solar:lock-keyhole-linear" width={14} />
              ),
            }
          : {}
      }
    >
      <Stack
        direction="row"
        spacing={1}
        flexWrap="wrap"
        useFlexGap
        sx={{
          pt: 1.25,
          pb: 1.25,
          borderTop: "1px solid",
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
                  <Iconify icon="solar:check-read-linear" width={12} />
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

      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", pr: 0.5 }}>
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

        {stepIndex === 2 && (
          <ParityCheckStep
            importDetail={importDetail}
            benchmark={selectedBenchmark}
            checking={createImport.isPending || runParity.isPending}
            fixing={applyFix.isPending}
            error={stepError}
            onRerunCheck={handleRerunCheck}
            onApplyFix={handleApplyFix}
          />
        )}

        {stepIndex === 3 && importDetail && (
          <LockReleaseStep
            importDetail={importDetail}
            benchmark={selectedBenchmark}
            environmentName={form.environmentName}
            onNameChange={(value) => updateForm({ environmentName: value })}
            error={stepError}
          />
        )}
      </Box>
    </ModalWrapper>
  );
}

ImportBenchmarkDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialBenchmarkId: PropTypes.string,
  initialRevision: PropTypes.string,
  supersedesEnvironmentId: PropTypes.string,
};
