/* eslint-disable react/prop-types */
import { Box, Button, IconButton, Typography, useTheme } from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useState } from "react";
import { ErrorBoundary } from "react-error-boundary";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import SelectionBar from "src/components/selection-bar";
import SideDrawer from "src/components/side-drawer";
import { evalDetailQuery } from "src/sections/evals/hooks/useEvalDetail";
import EvalPickerProvider from "./context/EvalPickerProvider";
import { useEvalPickerContext } from "./context/EvalPickerContext";
import EvalPickerList from "./EvalPickerList";
import EvalPickerConfigFull from "./EvalPickerConfigFull";
import EvalPickerCreateNew from "./EvalPickerCreateNew";
import { normalizeEvalPickerEval } from "./evalPickerValue";

const STEP_TITLES = {
  list: "Select Evaluation",
  config: "Configure Evaluation",
  create: "Create New Evaluation",
};

const EvalPickerContent = ({
  onStepChange,
  headerAction,
  progress,
  primaryLabel,
  showClose,
}) => {
  const theme = useTheme();
  const {
    step,
    setStep,
    selectedEval,
    setSelectedEval,
    onEvalAdded,
    onClose,
    skipConfig,
    isEditMode,
    keepOpenAfterSave,
    keepOpenAfterEditSave,
    ownsSelection,
    selectedEvals,
    setSelectedEvals,
    batch,
    setBatch,
  } = useEvalPickerContext();

  const queryClient = useQueryClient();
  const [isSaving, setIsSaving] = useState(false);

  // Notify parent when step changes (for drawer width)
  useEffect(() => {
    onStepChange?.(step);
  }, [step, onStepChange]);
  // Code evals have no judge model, so they never need the config step.
  // Everything else does unless a model is already resolved — the list row
  // carries no `model`, so the detail endpoint is the only source. It shares
  // the expand panel's cache entry, so an expanded row costs no extra fetch.
  const needsModelSelection = useCallback(
    async (evalData) => {
      const normalized = normalizeEvalPickerEval(evalData);
      if (normalized?.evalType === "code") return false;
      if (normalized?.model) return false;

      const templateId =
        normalized?.templateId || evalData?.template_id || evalData?.id;
      if (!templateId) return true;

      try {
        const detail = await queryClient.fetchQuery({
          ...evalDetailQuery(templateId),
          staleTime: 30000,
        });
        return !detail?.model;
      } catch {
        // Fail toward the config screen: adding a child with no model fails
        // silently at run time, while an unnecessary model picker doesn't.
        return true;
      }
    },
    [queryClient],
  );

  // From the list (expand → "Add Evaluation"), go directly to config.
  // When skipConfig is set, fire onEvalAdded immediately with the raw
  // eval metadata — used by composite eval child pickers where there's
  // no column mapping to resolve.
  const handleSelectEval = useCallback(
    async (evalData) => {
      if (skipConfig) {
        setIsSaving(true);
        try {
          if (await needsModelSelection(evalData)) {
            setSelectedEval(evalData);
            setStep("config");
            return;
          }
          await onEvalAdded?.(normalizeEvalPickerEval(evalData));
          onClose?.();
        } catch {
          // Parent handles error display
        } finally {
          setIsSaving(false);
        }
        return;
      }
      setSelectedEval(evalData);
      setStep("config");
    },
    [
      skipConfig,
      needsModelSelection,
      onEvalAdded,
      onClose,
      setSelectedEval,
      setStep,
    ],
  );

  // "Add selected" on the multi-select bar adds every ticked eval in one
  // pass. With skipConfig, the picks that need no model are added at once
  // and the rest get the config screen; otherwise each pick gets its config
  // screen in turn. Either way the picker isn't reopened between evals.
  const handleAddSelected = useCallback(async () => {
    const picks = selectedEvals;
    if (!picks.length) return;
    let toConfigure = picks;
    if (skipConfig) {
      setIsSaving(true);
      try {
        const needsConfig = await Promise.all(
          picks.map((evalData) => needsModelSelection(evalData)),
        );
        toConfigure = picks.filter((_, i) => needsConfig[i]);
        for (const evalData of picks.filter((_, i) => !needsConfig[i])) {
          await onEvalAdded?.(normalizeEvalPickerEval(evalData));
          setSelectedEvals((prev) => prev.filter((e) => e.id !== evalData.id));
        }
      } catch {
        // Parent handles error display; remaining picks stay ticked for retry.
        return;
      } finally {
        setIsSaving(false);
      }
      if (!toConfigure.length) {
        onClose?.();
        return;
      }
    }
    setSelectedEvals([]);
    setBatch({ queue: toConfigure.slice(1), total: toConfigure.length });
    setSelectedEval(toConfigure[0]);
    setStep("config");
  }, [
    selectedEvals,
    skipConfig,
    needsModelSelection,
    onEvalAdded,
    onClose,
    setSelectedEvals,
    setBatch,
    setSelectedEval,
    setStep,
  ]);

  // In edit mode, back closes the drawer (returns to the SavedEvalsList).
  // In create mode, back returns to the list step. Mid-pass, the picks not
  // yet added go back to being ticked so the user can change them.
  const handleBackToList = useCallback(() => {
    if (isEditMode) {
      onClose?.();
      return;
    }
    if (batch && selectedEval) {
      setSelectedEvals([selectedEval, ...batch.queue]);
    }
    setBatch(null);
    setSelectedEval(null);
    setStep("list");
  }, [
    isEditMode,
    onClose,
    batch,
    selectedEval,
    setSelectedEvals,
    setBatch,
    setSelectedEval,
    setStep,
  ]);

  const handleSaveEval = useCallback(
    async (evalConfig) => {
      setIsSaving(true);
      try {
        await onEvalAdded?.(evalConfig);
        if (isEditMode) {
          // Edit mode closes on save unless the host is walking a queue of
          // pre-selected evals (keepOpenAfterEditSave) and owns the close.
          if (!keepOpenAfterEditSave) onClose?.();
        } else if (batch?.queue.length) {
          // Mid multi-select pass: on to the next pick's config screen.
          setSelectedEval(batch.queue[0]);
          setBatch({ ...batch, queue: batch.queue.slice(1) });
        } else {
          setBatch(null);
          setSelectedEval(null);
          setStep("list");
          // When the host wants the picker to stay open (e.g. dataset
          // adds, where the user often queues several evals back-to-back),
          // skip the close so the user lands back on the list step
          // without re-opening the drawer.
          if (!keepOpenAfterSave) onClose?.();
        }
      } catch {
        // Keep on config screen if save fails
      } finally {
        setIsSaving(false);
      }
    },
    [
      isEditMode,
      onEvalAdded,
      onClose,
      batch,
      setBatch,
      setSelectedEval,
      setStep,
      keepOpenAfterSave,
      keepOpenAfterEditSave,
    ],
  );

  // Where the user is in a multi-select pass, on each config screen. A
  // host's own progress takes precedence.
  const batchProgress =
    batch?.total > 1 ? (
      <Typography variant="body2" color="text.secondary" noWrap>
        Evaluation {batch.total - batch.queue.length} of {batch.total}
      </Typography>
    ) : null;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        p: 2.5,
        backgroundColor: theme.palette.background.paper,
      }}
    >
      {/* Header — only show on list step (config/create have their own headers) */}
      {step === "list" && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            mb: 2,
          }}
        >
          <Typography variant="h6" fontWeight={600} sx={{ fontSize: "14px" }}>
            {STEP_TITLES[step]}
          </Typography>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            {headerAction}
            {ownsSelection && (
              <SelectionBar
                count={selectedEvals.length}
                noun="evaluation"
                actions={[
                  {
                    label: "Add selected",
                    icon: "solar:add-linear",
                    onClick: handleAddSelected,
                    disabled: isSaving,
                  },
                ]}
                onCancel={() => setSelectedEvals([])}
              />
            )}
            <Button
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={() => setStep("create")}
            >
              Create New Eval
            </Button>
            <IconButton onClick={onClose} size="small" sx={{ p: 0.5 }}>
              <Iconify icon="solar:close-linear" width={18} />
            </IconButton>
          </Box>
        </Box>
      )}

      {/* Step content */}
      <Box sx={{ flex: 1, overflow: "auto", minHeight: 0 }}>
        <ErrorBoundary
          fallbackRender={({ resetErrorBoundary }) => (
            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                alignItems: "center",
                justifyContent: "center",
                height: "100%",
                gap: 2,
                py: 8,
              }}
            >
              <Iconify
                icon="solar:danger-circle-linear"
                width={36}
                sx={{ color: "error.main" }}
              />
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ maxWidth: 400, textAlign: "center" }}
              >
                Something went wrong loading this evaluation.
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={() => {
                  handleBackToList();
                  resetErrorBoundary();
                }}
              >
                Back to list
              </Button>
            </Box>
          )}
          resetKeys={[step, selectedEval?.id]}
        >
          {step === "list" && (
            <EvalPickerList onSelectEval={handleSelectEval} />
          )}
          {step === "config" && selectedEval && (
            <EvalPickerConfigFull
              key={
                selectedEval?.templateId ||
                selectedEval?.template_id ||
                selectedEval?.id
              }
              evalData={selectedEval}
              onBack={handleBackToList}
              onSave={handleSaveEval}
              isSaving={isSaving}
              progress={progress ?? batchProgress}
              primaryLabel={primaryLabel}
              showClose={showClose}
            />
          )}
          {step === "create" && (
            <EvalPickerCreateNew
              onBack={handleBackToList}
              onSave={handleSaveEval}
            />
          )}
        </ErrorBoundary>
      </Box>
    </Box>
  );
};

/**
 * EvalPickerDrawer — Unified eval picker used across the platform.
 *
 * Flow: List → Preview → Config → Done
 *
 * @param {boolean} open - Whether the drawer is open
 * @param {function} onClose - Called when the drawer should close
 * @param {string} source - Source context: "dataset" | "tracing" | "simulation" | "task" | "custom"
 * @param {Array} sourceColumns - Available columns for variable auto-mapping
 * @param {function} onEvalAdded - Called with the configured eval object when user saves
 * @param {Array} existingEvals - Already-added evals (to disable re-adding)
 * @param {Array} addedEvals - Opt-in: already-added evals ({ id, name, meta }) shown in a collapsible "Added evaluations" box and left out of the list
 * @param {Object} addedEvalAction - Opt-in: one button per added row ({ label, onClick(addedEval), busyName?, disabled?, show?(addedEval) })
 * @param {boolean} requireInputs - Opt-in: refuse to add an eval that has no inputs to map
 * @param {boolean} hideCompositeCreate - Opt-in: "Create new" offers single evals only
 * @param {string} drawerType - MUI Drawer variant: "temporary" (default) or "persistent"
 * @param {number|string} width - Drawer width (default: 700px)
 */
const EvalPickerDrawer = ({
  open,
  onClose,
  source = "dataset",
  sourceId = "",
  sourceRowType = null,
  sourceColumns = [],
  excludeModels = null,
  onSourceColumnSearchChange,
  sourceColumnInventoryControls,
  extraColumns = [],
  onEvalAdded,
  existingEvals = [],
  // Names already in use where the eval is added; the default name avoids
  // them. Unlike existingEvals, they do not disable rows in the list.
  takenEvalNames = [],
  drawerType = "temporary",
  width = 960,
  // When editing an existing eval, pass its template info here to skip the
  // list step and open directly at the config step.
  initialEval = null,
  // Skip the column-mapping config step. The drawer fires onEvalAdded with
  // raw eval metadata the moment the user clicks "Add". Used by composite
  // eval child pickers.
  skipConfig = false,
  // Filters that are always applied to the list. Shape matches backend:
  // { eval_type?: string[], output_type?: string[] }.
  lockedFilters = null,
  // For create-simulate: pre-resolved preview snapshot built from the
  // form state. See CreateSimulationPreviewMode + EvalPickerProvider.
  sourcePreviewData = null,
  // When set, at least one mapping field must reference this column ID.
  // Used in the optimization context to ensure the optimized column is scored.
  requiredColumnId = "",
  // When true, the drawer stays open after a successful save so the user
  // can queue more evals back-to-back. Used by dataset adds where the
  // picker doubles as a multi-eval entry surface.
  keepOpenAfterSave = false,
  // Edit-mode counterpart to keepOpenAfterSave. Defaults false so every
  // existing edit caller keeps closing on save.
  keepOpenAfterEditSave = false,
  // Multi-select batch mode (all optional, all default to the current
  // single-add behavior). `multiSelect` renders a checkbox per list row
  // driven by `selectedIds`/`onToggleSelect`; `headerAction` sits in the
  // list header; `progress`/`primaryLabel` decorate the config step's
  // action bar/primary button; `showClose` adds a close control to the
  // config header for hosts that walk a queue. With `multiSelect` and no
  // `onToggleSelect`, the picker keeps the selection itself: a selection
  // bar's "Add selected" adds every ticked eval in one pass, calling
  // `onEvalAdded` once per eval and closing after the last.
  multiSelect = false,
  selectedIds = null,
  onToggleSelect = null,
  headerAction = null,
  progress = null,
  primaryLabel = null,
  showClose = false,
  // Extra styles merged onto the drawer paper.
  paperSx = null,
  sourceFilters = null,
  onFiltersChange = null,
  // { startDate, endDate } the source's preview rows are scoped to. Without
  // an explicit created_at filter the backend defaults to a 30-day lookback,
  // so previews for older data come back empty.
  sourceTimeWindow = null,
  // Opt-in "Added evaluations" box: the evals already on the caller, listed
  // in their own collapsible box instead of as rows in the list;
  // `addedEvalAction` adds one button per row.
  addedEvals = null,
  addedEvalAction = null,
  // Opt-in: refuse to add an eval that has no inputs to map.
  requireInputs = false,
  // Opt-in: for hosts that can't grade a composite eval, "Create new" drops
  // its Composite mode.
  hideCompositeCreate = false,
  // Opt-in: the context options a new eval starts with, ticked and untickable.
  defaultContextOptions = null,
  // Opt-in: the caller has run its evals already, and evaluates those rows
  // again once an eval on it runs another version.
  hasEarlierResults = false,
}) => {
  const [currentStep, setCurrentStep] = useState("list");
  const drawerSize =
    currentStep === "config" || currentStep === "create"
      ? "lg"
      : typeof width === "number" && width <= 480
        ? "sm"
        : typeof width === "number" && width >= 900
          ? "lg"
          : "md";

  return (
    <SideDrawer
      size={drawerSize}
      open={open}
      variant={drawerType}
      onClose={onClose}
      PaperProps={{
        sx: (theme) => ({
          // The config and create steps need more room than the DS "lg" width.
          ...(currentStep === "config" || currentStep === "create"
            ? { width: "min(1120px, 90vw)", maxWidth: "min(1120px, 95vw)" }
            : {}),
          height: "100vh",
          position: "fixed",
          zIndex: 10,
          boxShadow: theme.customShadows?.drawer || theme.shadows[16],
          borderRadius: "0px !important",
          ...paperSx,
        }),
      }}
      ModalProps={{
        BackdropProps: {
          style: {
            backgroundColor: "transparent",
          },
        },
      }}
    >
      <EvalPickerProvider
        key={initialEval?.userEvalId || initialEval?.id || "new"}
        source={source}
        sourceId={sourceId}
        sourceRowType={sourceRowType}
        sourceColumns={sourceColumns}
        excludeModels={excludeModels}
        onSourceColumnSearchChange={onSourceColumnSearchChange}
        sourceColumnInventoryControls={sourceColumnInventoryControls}
        extraColumns={extraColumns}
        sourcePreviewData={sourcePreviewData}
        existingEvals={existingEvals}
        takenEvalNames={takenEvalNames}
        onEvalAdded={onEvalAdded}
        onClose={onClose}
        initialEval={initialEval}
        skipConfig={skipConfig}
        lockedFilters={lockedFilters}
        requiredColumnId={requiredColumnId}
        keepOpenAfterSave={keepOpenAfterSave}
        keepOpenAfterEditSave={keepOpenAfterEditSave}
        multiSelect={multiSelect}
        selectedIds={selectedIds}
        onToggleSelect={onToggleSelect}
        sourceFilters={sourceFilters}
        onFiltersChange={onFiltersChange}
        sourceTimeWindow={sourceTimeWindow}
        addedEvals={addedEvals}
        addedEvalAction={addedEvalAction}
        requireInputs={requireInputs}
        hideCompositeCreate={hideCompositeCreate}
        defaultContextOptions={defaultContextOptions}
        hasEarlierResults={hasEarlierResults}
      >
        <EvalPickerContent
          onStepChange={setCurrentStep}
          headerAction={headerAction}
          progress={progress}
          primaryLabel={primaryLabel}
          showClose={showClose}
        />
      </EvalPickerProvider>
    </SideDrawer>
  );
};

EvalPickerDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  source: PropTypes.string,
  sourceId: PropTypes.string,
  sourceRowType: PropTypes.string,
  sourceColumns: PropTypes.array,
  excludeModels: PropTypes.arrayOf(PropTypes.string),
  onSourceColumnSearchChange: PropTypes.func,
  sourceColumnInventoryControls: PropTypes.node,
  extraColumns: PropTypes.array,
  onEvalAdded: PropTypes.func,
  existingEvals: PropTypes.array,
  takenEvalNames: PropTypes.arrayOf(PropTypes.string),
  drawerType: PropTypes.string,
  width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  initialEval: PropTypes.object,
  skipConfig: PropTypes.bool,
  lockedFilters: PropTypes.object,
  sourcePreviewData: PropTypes.object,
  requiredColumnId: PropTypes.string,
  keepOpenAfterSave: PropTypes.bool,
  keepOpenAfterEditSave: PropTypes.bool,
  multiSelect: PropTypes.bool,
  selectedIds: PropTypes.object,
  onToggleSelect: PropTypes.func,
  headerAction: PropTypes.node,
  progress: PropTypes.node,
  primaryLabel: PropTypes.string,
  showClose: PropTypes.bool,
  paperSx: PropTypes.object,
  sourceFilters: PropTypes.array,
  onFiltersChange: PropTypes.func,
  sourceTimeWindow: PropTypes.shape({
    startDate: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
    endDate: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  }),
  addedEvals: PropTypes.array,
  addedEvalAction: PropTypes.shape({
    label: PropTypes.string.isRequired,
    onClick: PropTypes.func.isRequired,
    busyName: PropTypes.string,
    disabled: PropTypes.bool,
    show: PropTypes.func,
  }),
  requireInputs: PropTypes.bool,
  hideCompositeCreate: PropTypes.bool,
  defaultContextOptions: PropTypes.arrayOf(PropTypes.string),
  hasEarlierResults: PropTypes.bool,
};

export default EvalPickerDrawer;
