import {
  Box,
  Button,
  Checkbox,
  Chip,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Divider,
  FormControlLabel,
  IconButton,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import PropTypes from "prop-types";
import React, { useRef, useState } from "react";
import Iconify from "src/components/iconify";
import EvalPickerDrawer from "src/sections/common/EvalPicker/EvalPickerDrawer";
import { useCompositeChildrenSchemas } from "../hooks/useCompositeChildrenKeys";
import { canonicalEntries } from "src/utils/utils";
import CompositeAxisTabs, { axisToLockedFilters } from "./CompositeAxisTabs";
import { buildCompositeChildRunConfig } from "../Helpers/compositeRuntimeConfig";
import {
  AGGREGATION_COPY,
  VOTE_AGGREGATIONS,
  VOTE_PASS_LINE,
  removeRow,
  rowKeyOf,
  templateRowsOf,
  usesWeights,
} from "src/sections/common/EvalTypes/compositeModel";
import CompositeChildControls from "../types/CompositeChildControls";
import CompositeJuryReport from "../types/CompositeJuryReport";
import CompositeAddCheck from "../types/CompositeAddCheck";
import CompositeIssues from "../types/CompositeIssues";
import CompositeWeightsEditor, {
  buildPreservedChildWeights,
} from "./CompositeWeightsEditor";
import JuryPanel from "../jury/JuryPanel";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { isPrototypeMode } from "src/utils/prototype";

const AGGREGATION_OPTIONS = [
  { value: "weighted_avg", label: "Weighted Average" },
  { value: "avg", label: "Average" },
  { value: "min", label: "Minimum (safety gate)" },
  { value: "max", label: "Maximum" },
  { value: "pass_rate", label: "Pass Rate" },
  // W7-5: vote rules over the children's verdicts.
  ...VOTE_AGGREGATIONS,
];

const AGGREGATION_DESCRIPTIONS = {
  weighted_avg:
    "Sum of (score × weight) divided by sum of weights. Set weights on each child below.",
  avg: "Simple average of all child scores.",
  min: "Composite equals the lowest child score — useful as a safety gate.",
  max: "Composite equals the highest child score.",
  pass_rate: "Fraction of children that met their own pass threshold.",
  ...AGGREGATION_COPY,
};

/**
 * Editable panel for composite eval configuration.
 *
 * Controlled component — parent owns state. Read-only if `editable={false}`.
 * When editable, calls the provided onChange* handlers on any change; parent
 * is responsible for marking dirty and persisting via the update API.
 */
const CompositeDetailPanel = ({
  name,
  description,
  aggregationEnabled,
  aggregationFunction,
  compositeChildAxis = "pass_fail",
  children: childrenList = [],
  childWeights = {},
  editable = false,
  disabled = false,
  // When true AND `editable` is false, weight inputs stay interactive so
  // callers (e.g. the EvalPicker) can collect per-binding weight
  // overrides without exposing the full composite edit surface
  // (add/remove children, switch axis, rename, etc.).
  weightEditable = false,
  // Forward source context to the inner child picker so the EvalPicker
  // can show its mapping screen for each child. When omitted (e.g. when
  // editing a composite from /evals/create with no source bound), the
  // child picker falls back to the original direct-add behaviour.
  // pickerSource carries the parent's source type ("dataset", "task",
  // "tracing", ...) so children re-use the same test mode instead of
  // getting forced into DatasetTestMode.
  pickerSource = "",
  pickerSourceId = "",
  pickerSourceRowType = null,
  pickerSourceColumns = [],
  pickerSourceFilters = null,
  pickerOnFiltersChange = null,
  onNameChange,
  onDescriptionChange,
  onAggregationEnabledChange,
  onAggregationFunctionChange,
  onCompositeChildAxisChange,
  onChildrenChange,
  onChildWeightsChange,
  // W7-5: the saved composite's id (its jury report on a run).
  templateId = null,
}) => {
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pendingAxis, setPendingAxis] = useState(null);

  const showWeightInput =
    aggregationEnabled && usesWeights(aggregationFunction);
  const weightsInteractive = !disabled && (editable || weightEditable);

  const handleAxisRequested = (nextAxis) => {
    if (nextAxis === compositeChildAxis) return;
    if (childrenList.length > 0) {
      setPendingAxis(nextAxis);
      return;
    }
    onCompositeChildAxisChange?.(nextAxis);
  };

  const confirmAxisSwitch = () => {
    if (!pendingAxis) return;
    onChildrenChange?.([]);
    onChildWeightsChange?.({});
    onCompositeChildAxisChange?.(pendingAxis);
    setPendingAxis(null);
  };

  // Accepts both shapes:
  //   - skipConfig=true raw eval metadata: { id, name, evalType, ... }
  //   - skipConfig=false EvalPickerConfigFull payload:
  //     { templateId, evalTemplateId, name, evalType, mapping,
  //       versionId, ... }
  // The latter is sent when the user goes through the config screen
  // for a child eval (playground + version + settings + mapping).
  // The picker adds several children in one multi-select pass, so each add
  // appends to the list the previous one produced (latestChildren), not to
  // this render's copy. The picker closes itself once its pass is done.
  const latestChildren = useRef(childrenList);
  latestChildren.current = childrenList;
  const handleEvalAdded = (evalMeta) => {
    const childId =
      evalMeta?.id || evalMeta?.templateId || evalMeta?.evalTemplateId;
    if (!childId) return;
    const current = latestChildren.current;
    if (current.some((c) => c.child_id === childId)) return;
    const params =
      evalMeta?.params ||
      evalMeta?.config?.params ||
      evalMeta?.config?.run_config?.params;
    const runConfig = buildCompositeChildRunConfig(evalMeta);
    const childConfig = {
      ...(params && typeof params === "object" && Object.keys(params).length > 0
        ? { params }
        : {}),
      ...(Object.keys(runConfig).length > 0 ? { run_config: runConfig } : {}),
    };
    const next = [
      ...current,
      {
        child_id: childId,
        child_name: evalMeta.name || childId,
        order: current.length,
        eval_type: evalMeta.evalType || evalMeta.eval_type || "llm",
        weight: 1.0,
        // Persist the per-child version the user pinned in the picker
        // so the composite always invokes this exact version. Stored as
        // `pinned_version_id` for the backend; the human-readable
        // `pinned_version_number` is resolved server-side on fetch.
        ...(evalMeta.versionId
          ? { pinned_version_id: evalMeta.versionId }
          : {}),
        // Persist the per-child variable mapping the user just configured.
        // Backend `composite_runner` uses it when resolving each child's
        // variables against the dataset row at evaluation time.
        ...(evalMeta.mapping && Object.keys(evalMeta.mapping).length
          ? { mapping: evalMeta.mapping }
          : {}),
        ...(Object.keys(childConfig).length ? { config: childConfig } : {}),
      },
    ];
    latestChildren.current = next;
    onChildrenChange?.(next);
  };

  const handleRemoveChild = (childId, row) => {
    const next = removeRow(childrenList, rowKeyOf(row));
    onChildrenChange?.(next);
    if (
      childWeights[childId] != null &&
      !next.some((c) => c.child_id === childId)
    ) {
      const nextWeights = { ...childWeights };
      delete nextWeights[childId];
      onChildWeightsChange?.(nextWeights);
    }
  };

  const handleWeightChange = (childId, value) => {
    onChildWeightsChange?.({
      ...buildPreservedChildWeights(childrenList, childWeights),
      [childId]: parseFloat(value) || 0,
    });
  };

  // Per-child function_params_schema / config_params_desc, fetched from
  // the child template detail endpoint. Shares the react-query cache
  // with useCompositeChildrenUnionKeys, so the only cost is one request
  // per unique child id across both hooks.
  // W7-5: a task-suite check has no template to read.
  const childSchemas = useCompositeChildrenSchemas(
    templateRowsOf(childrenList),
  );
  const paramsInteractive = !disabled && (editable || weightEditable);

  const handleChildParamChange = (childId, paramKey, rawValue) => {
    const next = childrenList.map((c) => {
      if (c.child_id !== childId) return c;
      const prevConfig =
        c.config && typeof c.config === "object" ? c.config : {};
      const prevParams =
        prevConfig.params && typeof prevConfig.params === "object"
          ? prevConfig.params
          : {};
      const nextParams = { ...prevParams };
      if (rawValue === "" || rawValue === null || rawValue === undefined) {
        delete nextParams[paramKey];
      } else {
        nextParams[paramKey] = rawValue;
      }
      const nextConfig = { ...prevConfig };
      if (Object.keys(nextParams).length > 0) {
        nextConfig.params = nextParams;
      } else {
        delete nextConfig.params;
      }
      return { ...c, config: nextConfig };
    });
    onChildrenChange?.(next);
  };

  // Schema entries the user can override on the composite binding.
  // Variables that are already mapped via the picker are excluded — they
  // come from the dataset row, not as static params.
  const visibleParamEntries = (child) => {
    const schema = childSchemas[child.child_id];
    if (!schema?.functionParamsSchema) return [];
    const requiredVars = new Set(schema.requiredKeys || []);
    return canonicalEntries(schema.functionParamsSchema).filter(
      ([key]) => !requiredVars.has(key),
    );
  };

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <Box>
        <Typography
          typography="s1"
          fontWeight={"fontWeightMedium"}
          color="text.primary"
          sx={{ mb: 0.5 }}
        >
          Composite Configuration
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block" }}
        >
          A composite eval bundles several child evals that all score the same
          input — each on a different dimension (e.g. accuracy, tone, safety) —
          and optionally rolls them into one combined score.
        </Typography>
      </Box>

      {/* Name */}
      {editable ? (
        <Box>
          <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
            Name
            <Box component="span" sx={{ color: "status.danger.fg", ml: 0.25 }}>
              *
            </Box>
          </Typography>
          <TextField
            fullWidth
            size="small"
            value={name || ""}
            onChange={(e) =>
              onNameChange?.(
                e.target.value.toLowerCase().replace(/[^a-z0-9_-]/g, ""),
              )
            }
            disabled={disabled}
            helperText="Lowercase letters, numbers, hyphens, underscores only"
          />
        </Box>
      ) : (
        <Typography
          typography="s1"
          fontWeight={"fontWeightRegular"}
          color="text.secondary"
        >
          {name}
          {description ? ` — ${description}` : ""}
        </Typography>
      )}

      {/* Description — editable mode only */}
      {editable && (
        <Box>
          <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
            Description
          </Typography>
          <TextField
            fullWidth
            size="small"
            multiline
            minRows={2}
            placeholder="Describe what this composite evaluates"
            value={description || ""}
            onChange={(e) => onDescriptionChange?.(e.target.value)}
            disabled={disabled}
          />
        </Box>
      )}

      {/* Child axis tab selector — locked once children are added */}
      {editable && (
        <CompositeAxisTabs
          value={compositeChildAxis}
          onChange={handleAxisRequested}
          disabled={disabled || childrenList.length > 0}
        />
      )}

      {/* Aggregation settings */}
      <Box
        sx={{
          p: 1.5,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "flex-start",
            justifyContent: "space-between",
            mb: aggregationEnabled ? 2 : 0,
            gap: 1,
          }}
        >
          <Box>
            <Typography variant="body2" fontWeight={600}>
              Aggregate child eval scores
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", mt: 0.25 }}
            >
              When on, child scores are combined into a single composite score.
              When off, each child runs independently.
            </Typography>
          </Box>
          {editable ? (
            <FormControlLabel
              control={
                <Checkbox
                  checked={!!aggregationEnabled}
                  onChange={(e) =>
                    onAggregationEnabledChange?.(e.target.checked)
                  }
                  disabled={disabled}
                />
              }
              label=""
              sx={{ m: 0 }}
            />
          ) : (
            <Chip
              size="small"
              label={aggregationEnabled ? "ON" : "OFF"}
              color={aggregationEnabled ? "success" : "default"}
            />
          )}
        </Box>

        {aggregationEnabled && (
          <Box>
            <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
              Aggregation function
            </Typography>
            {editable ? (
              <Select
                fullWidth
                size="small"
                value={aggregationFunction || "weighted_avg"}
                onChange={(e) => onAggregationFunctionChange?.(e.target.value)}
                disabled={disabled}
              >
                {AGGREGATION_OPTIONS.map((opt) => (
                  <MenuItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </MenuItem>
                ))}
              </Select>
            ) : (
              <Typography variant="body2">
                {AGGREGATION_OPTIONS.find(
                  (o) => o.value === aggregationFunction,
                )?.label || aggregationFunction}
              </Typography>
            )}
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", mt: 0.75 }}
            >
              {AGGREGATION_DESCRIPTIONS[aggregationFunction] || ""}
            </Typography>
            {VOTE_PASS_LINE[aggregationFunction] ? (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ display: "block", mt: 0.25, fontWeight: 600 }}
              >
                {VOTE_PASS_LINE[aggregationFunction]}
              </Typography>
            ) : null}
          </Box>
        )}
      </Box>

      <Divider />

      {/* Interactive normalized weights panel (preserves omitted child weights for E735-4) */}
      {showWeightInput && childrenList.length > 0 && (
        <CompositeWeightsEditor
          childrenList={childrenList}
          childWeights={childWeights}
          onChildWeightsChange={onChildWeightsChange}
          disabled={!weightsInteractive}
        />
      )}

      {/* Child list */}
      <Box>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
          sx={{ mb: 0.5 }}
        >
          Children ({childrenList.length})
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", mb: 1 }}
        >
          Add evals that score the same input on different dimensions (e.g.
          accuracy, tone, safety); aggregation above combines them.
        </Typography>
        <Stack spacing={1}>
          {childrenList.map((child) => {
            const paramEntries = visibleParamEntries(child);
            const childParams =
              (child?.config && typeof child.config === "object"
                ? child.config.params
                : null) || {};
            const schemaDesc =
              childSchemas[child.child_id]?.configParamsDesc || {};
            return (
              <Box
                key={rowKeyOf(child)}
                sx={{
                  display: "flex",
                  flexDirection: "column",
                  gap: 1,
                  p: 1.25,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                  }}
                >
                  <Typography
                    variant="body2"
                    sx={{
                      color: "primary.main",
                      fontWeight: 600,
                      minWidth: 24,
                    }}
                  >
                    #{child.order + 1}
                  </Typography>
                  <Box sx={{ flex: 1, minWidth: 0 }}>
                    <Typography
                      variant="body2"
                      sx={{
                        fontWeight: 600,
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {child.child_name}
                    </Typography>
                    {child.eval_type && (
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        title={
                          child.pinned_version_number != null
                            ? `A child can use saved version configuration, current template settings and child overrides.`
                            : undefined
                        }
                      >
                        {child.eval_type}
                        {child.pinned_version_number != null
                          ? ` · recorded v${child.pinned_version_number}`
                          : ""}
                      </Typography>
                    )}
                  </Box>
                  {showWeightInput && (
                    <TextField
                      size="small"
                      type="number"
                      label="Weight"
                      inputProps={{ min: 0, step: 0.1 }}
                      value={
                        (child.seat > 1 || child.kind === "check"
                          ? child.weight
                          : childWeights[child.child_id]) ??
                        (child.weight != null ? child.weight : 1.0)
                      }
                      onChange={(e) =>
                        child.seat > 1 || child.kind === "check"
                          ? onChildrenChange?.(
                              childrenList.map((c) =>
                                rowKeyOf(c) === rowKeyOf(child)
                                  ? {
                                      ...c,
                                      weight: parseFloat(e.target.value) || 0,
                                    }
                                  : c,
                              ),
                            )
                          : handleWeightChange(child.child_id, e.target.value)
                      }
                      disabled={!weightsInteractive}
                      sx={{ width: 90 }}
                    />
                  )}
                  {!showWeightInput &&
                    child.weight != null &&
                    child.weight !== 1 && (
                      <Chip
                        size="small"
                        label={`weight: ${child.weight}`}
                        variant="outlined"
                      />
                    )}
                  {editable && (
                    <IconButton
                      size="small"
                      onClick={() => handleRemoveChild(child.child_id, child)}
                      disabled={disabled}
                    >
                      <Iconify icon="solar:trash-bin-trash-bold" width={14} />
                    </IconButton>
                  )}
                </Box>
                {/* W7-5: the child's judge, level and jury seats */}
                {isPrototypeMode() && (
                  <CompositeChildControls
                    child={child}
                    rows={childrenList}
                    onChildrenChange={editable ? onChildrenChange : undefined}
                    disabled={disabled}
                  />
                )}
                {paramEntries.length > 0 && (
                  <Box
                    sx={{
                      display: "flex",
                      flexDirection: "column",
                      gap: 0.75,
                      pl: 4,
                      pr: 0.5,
                    }}
                  >
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ fontWeight: 600 }}
                    >
                      Parameters
                    </Typography>
                    {paramEntries.map(([key, schema]) => {
                      const isNumeric =
                        schema?.type === "integer" || schema?.type === "number";
                      const value = childParams[key];
                      return (
                        <TextField
                          key={key}
                          size="small"
                          type={isNumeric ? "number" : "text"}
                          label={key}
                          placeholder={`Enter ${key}`}
                          required={Boolean(schema?.required)}
                          helperText={schemaDesc[key]}
                          value={value ?? ""}
                          onChange={(e) =>
                            handleChildParamChange(
                              child.child_id,
                              key,
                              e.target.value,
                            )
                          }
                          disabled={!paramsInteractive}
                        />
                      );
                    })}
                  </Box>
                )}
              </Box>
            );
          })}

          {childrenList.length === 0 && (
            <Typography
              variant="caption"
              color="text.disabled"
              sx={{
                display: "block",
                py: 1.5,
                px: 1.25,
                borderRadius: 1,
                border: "1px dashed",
                borderColor: "divider",
              }}
            >
              No child evals yet — add 2 or more to combine into one score.
            </Typography>
          )}

          {editable && (
            <Button
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={() => setPickerOpen(true)}
              disabled={disabled}
              sx={{
                mt: 0.5,
                alignSelf: "flex-start",
              }}
            >
              Add evaluation
            </Button>
          )}
          {/* W7-5: a task-suite check as a child */}
          {isPrototypeMode() && editable && onChildrenChange ? (
            <CompositeAddCheck
              rows={childrenList}
              onChildrenChange={onChildrenChange}
              disabled={disabled}
            />
          ) : null}
          {/* W7-5: why the composite cannot be saved yet */}
          <CompositeIssues
            aggregation={aggregationEnabled ? aggregationFunction : null}
            rows={childrenList}
            weights={childWeights}
          />
        </Stack>
      </Box>

      {/* W7-5: the jury on a run (saved composites) */}
      {templateId && isPrototypeMode() ? (
        <CompositeJuryReport templateId={templateId} />
      ) : null}
      {templateId && !isPrototypeMode() && isSurfaceShown("evals.jury") ? (
        <JuryPanel
          key={templateId}
          templateId={templateId}
          childrenList={childrenList}
          editable={editable}
          disabled={disabled}
        />
      ) : null}

      {editable && (
        <EvalPickerDrawer
          open={pickerOpen}
          onClose={() => setPickerOpen(false)}
          onEvalAdded={handleEvalAdded}
          existingEvals={childrenList.map((c) => ({ id: c.child_id }))}
          // Add children directly with template defaults; mapping is
          // resolved at composite level.
          skipConfig
          // Tick several evals and add them as children in one pass.
          multiSelect
          source={pickerSource || (pickerSourceId ? "dataset" : "composite")}
          sourceId={pickerSourceId || ""}
          sourceRowType={pickerSourceRowType}
          sourceColumns={pickerSourceColumns || []}
          sourceFilters={pickerSourceFilters}
          onFiltersChange={pickerOnFiltersChange}
          lockedFilters={axisToLockedFilters(compositeChildAxis)}
        />
      )}

      <ClosableDialog
        open={Boolean(pendingAxis)}
        onClose={() => setPendingAxis(null)}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 560 } }}
      >
        <DialogTitle sx={{ fontSize: "14px", fontWeight: 600 }}>
          Change child evaluation type?
        </DialogTitle>
        <DialogContent>
          <DialogContentText sx={{ fontSize: "11px" }}>
            Switching the child evaluation type will clear the current{" "}
            {childrenList.length} child
            {childrenList.length === 1 ? "" : "ren"} because they don&apos;t
            match the new type. Continue?
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button size="small" onClick={() => setPendingAxis(null)}>
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="warning"
            onClick={confirmAxisSwitch}
          >
            Clear &amp; switch
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Box>
  );
};

CompositeDetailPanel.propTypes = {
  name: PropTypes.string,
  description: PropTypes.string,
  aggregationEnabled: PropTypes.bool,
  aggregationFunction: PropTypes.string,
  compositeChildAxis: PropTypes.string,
  children: PropTypes.array,
  childWeights: PropTypes.object,
  editable: PropTypes.bool,
  disabled: PropTypes.bool,
  weightEditable: PropTypes.bool,
  pickerSource: PropTypes.string,
  pickerSourceId: PropTypes.string,
  pickerSourceRowType: PropTypes.string,
  pickerSourceColumns: PropTypes.array,
  pickerSourceFilters: PropTypes.array,
  pickerOnFiltersChange: PropTypes.func,
  onNameChange: PropTypes.func,
  onDescriptionChange: PropTypes.func,
  onAggregationEnabledChange: PropTypes.func,
  onAggregationFunctionChange: PropTypes.func,
  onCompositeChildAxisChange: PropTypes.func,
  onChildrenChange: PropTypes.func,
  onChildWeightsChange: PropTypes.func,
  templateId: PropTypes.string,
};

export default CompositeDetailPanel;
