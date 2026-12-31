import React, { useState, useCallback, useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { EvalPickerContext } from "./EvalPickerContext";
import { normalizeEvalPickerEval } from "../evalPickerValue";

const EvalPickerProvider = ({
  children,
  source = "dataset",
  sourceId = "",
  sourceRowType = null,
  sourceColumns = [],
  excludeModels = null,
  onSourceColumnSearchChange,
  sourceColumnInventoryControls,
  extraColumns = [],
  existingEvals = [],
  takenEvalNames = [],
  onEvalAdded,
  onClose,
  // When editing an existing eval, skip the list and open config directly
  initialEval = null,
  // When true, picking an eval fires onEvalAdded directly from the list
  // without stepping into the column-mapping config screen. Used by
  // composite eval child pickers where the parent composite owns the mapping.
  skipConfig = false,
  // Filters that are always applied to the list and cannot be removed by
  // the user. Shape: { eval_type?: string[], output_type?: string[] }.
  lockedFilters = null,
  // Pre-resolved preview data for create-simulate mode. Shape:
  // { sim_call_type, simulation_name, simulation_type, agent_definition,
  //   agent_version, simulator_agent, prompt_template, scenario_info,
  //   scenario_columns }. Used by CreateSimulationPreviewMode to render
  // real agent/persona/scenario values alongside placeholder runtime
  // fields so users can bind eval variables before the sim runs.
  sourcePreviewData = null,
  // When set, at least one mapping field must reference this column ID.
  // Used in the optimization context to ensure the optimized column is scored.
  requiredColumnId = "",
  // When true, a successful save returns to the list step but does NOT
  // close the drawer — used by dataset adds where the picker is also a
  // multi-eval entry surface.
  keepOpenAfterSave = false,
  // Edit-mode counterpart to keepOpenAfterSave. Edit mode (initialEval set)
  // has always closed on save regardless of keepOpenAfterSave; this opt-in
  // flag keeps the drawer open so a host can walk a queue of pre-selected
  // evals through their config screens. Defaults false so every existing
  // edit caller is unchanged.
  keepOpenAfterEditSave = false,
  // Multi-select list mode. When true the list renders a checkbox per row
  // driven by selectedIds/onToggleSelect. Defaults off so the single-add
  // list is byte-identical. Without a host onToggleSelect the picker keeps
  // the ticked evals itself and adds them in one pass.
  multiSelect = false,
  selectedIds = null,
  onToggleSelect = null,
  sourceFilters = null,
  onFiltersChange = null,
  sourceTimeWindow = null,
  // Opt-in "Added evaluations" box: the evals already on the caller, listed
  // in their own collapsible box instead of as rows in the list;
  // `addedEvalAction` adds one button per row.
  addedEvals = null,
  addedEvalAction = null,
  // Opt-in: refuse to add an eval that has no inputs to map.
  requireInputs = false,
  hideCompositeCreate = false,
  // Opt-in: context options a new eval starts with ticked (e.g. ["call_context"]).
  defaultContextOptions = null,
  // Opt-in: the caller has run its evals already, and evaluates those rows
  // again once an eval on it runs another version.
  hasEarlierResults = false,
}) => {
  const [step, setStep] = useState(initialEval ? "config" : "list");
  const [selectedEval, setSelectedEvalState] = useState(
    normalizeEvalPickerEval(initialEval),
  );
  // True when the drawer was opened in edit mode (initialEval was provided).
  // In edit mode the back button closes the drawer instead of going to list.
  const isEditMode = !!initialEval;

  // When initialEval changes (e.g. user clicks Edit on a different eval),
  // jump to config with that eval pre-selected.
  useEffect(() => {
    if (initialEval) {
      setSelectedEvalState(normalizeEvalPickerEval(initialEval));
      setStep("config");
    }
  }, [initialEval]);

  const setSelectedEval = useCallback((evalData) => {
    setSelectedEvalState(normalizeEvalPickerEval(evalData));
  }, []);

  // Built-in multi-select, used when the host doesn't keep the selection
  // itself: the ticked evals, in the order they were ticked, and the pass
  // that is walking them.
  const ownsSelection = multiSelect && !onToggleSelect;
  const [selectedEvals, setSelectedEvals] = useState([]);
  const [batch, setBatch] = useState(null);
  const ownSelectedIds = useMemo(
    () => new Set(selectedEvals.map((e) => e.id)),
    [selectedEvals],
  );
  const toggleSelectedEval = useCallback((evalItem) => {
    setSelectedEvals((prev) =>
      prev.some((e) => e.id === evalItem.id)
        ? prev.filter((e) => e.id !== evalItem.id)
        : [...prev, evalItem],
    );
  }, []);

  const handleReset = useCallback(() => {
    setStep("list");
    setSelectedEvalState(null);
    setSelectedEvals([]);
    setBatch(null);
  }, []);

  const handleClose = useCallback(() => {
    handleReset();
    onClose?.();
  }, [handleReset, onClose]);

  const filterForm = useForm({
    defaultValues: { filters: sourceFilters || [] },
  });

  return (
    <EvalPickerContext.Provider
      value={{
        step,
        setStep,
        source,
        sourceId,
        sourceRowType,
        sourceColumns,
        excludeModels,
        onSourceColumnSearchChange,
        sourceColumnInventoryControls,
        extraColumns,
        sourcePreviewData,
        selectedEval,
        setSelectedEval,
        existingEvals,
        takenEvalNames,
        onEvalAdded,
        onClose: handleClose,
        reset: handleReset,
        skipConfig,
        lockedFilters,
        isEditMode,
        requiredColumnId,
        keepOpenAfterSave,
        keepOpenAfterEditSave,
        multiSelect,
        selectedIds: ownsSelection ? ownSelectedIds : selectedIds,
        onToggleSelect: ownsSelection ? toggleSelectedEval : onToggleSelect,
        ownsSelection,
        selectedEvals,
        setSelectedEvals,
        batch,
        setBatch,
        sourceFilters,
        onFiltersChange,
        sourceTimeWindow,
        filterForm,
        addedEvals,
        addedEvalAction,
        requireInputs,
        hideCompositeCreate,
        defaultContextOptions,
        hasEarlierResults,
      }}
    >
      {children}
    </EvalPickerContext.Provider>
  );
};

EvalPickerProvider.propTypes = {
  children: PropTypes.node.isRequired,
  source: PropTypes.string,
  sourceId: PropTypes.string,
  sourceRowType: PropTypes.string,
  sourceColumns: PropTypes.array,
  excludeModels: PropTypes.arrayOf(PropTypes.string),
  onSourceColumnSearchChange: PropTypes.func,
  sourceColumnInventoryControls: PropTypes.node,
  extraColumns: PropTypes.array,
  existingEvals: PropTypes.array,
  takenEvalNames: PropTypes.arrayOf(PropTypes.string),
  onEvalAdded: PropTypes.func,
  onClose: PropTypes.func,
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

export default EvalPickerProvider;
