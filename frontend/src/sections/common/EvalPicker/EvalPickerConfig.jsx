import {
  Autocomplete,
  Box,
  Button,
  Chip,
  Divider,
  IconButton,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Iconify from "src/components/iconify";
import { LoadingButton } from "@mui/lab";
import { format } from "date-fns";
import {
  DEFAULT_EVAL_MODEL,
  getEvalBaseName,
} from "src/sections/common/EvaluationDrawer/common";
import ModelSelector, {
  FAGI_MODEL_VALUES,
} from "src/sections/evals/components/ModelSelector";
import JevOutputConfig from "src/sections/evals/components/JevOutputConfig";
import { hasExtraJevMessages } from "src/sections/evals/utils/jevMapping";
import useDecisionBinding, {
  normalizeDecisionOutput,
} from "./useDecisionBinding";
import { useFeatureLocked, CAPABILITY } from "src/hooks/useCapabilities";
import { useEvalPickerContext } from "./context/EvalPickerContext";
import { normalizeEvalPickerEval } from "./evalPickerValue";

/**
 * Auto-map eval variables to source columns by matching names.
 *
 * Normalization strips `_`, `-`, `.`, and whitespace so a variable
 * named `agent_name` or `agentname` auto-maps onto the dot-hierarchy
 * column `agent.name` introduced in the 2026-04-13 vocabulary switch.
 */
function autoMapVariables(variables, sourceColumns) {
  const mapping = {};
  if (!variables?.length || !sourceColumns?.length) return mapping;

  const normalize = (s) =>
    String(s || "")
      .toLowerCase()
      .replace(/[_\s.-]/g, "");

  for (const variable of variables) {
    const varLower = normalize(variable);

    // Exact match
    const exact = sourceColumns.find((col) => {
      const colName = (
        col.headerName ||
        col.field ||
        col.name ||
        col.label ||
        col
      ).toString();
      return colName === variable;
    });

    if (exact) {
      mapping[variable] = (
        exact.field ||
        exact.headerName ||
        exact.name ||
        exact.label ||
        exact
      ).toString();
      continue;
    }

    // Case-insensitive match (strips dots/underscores/dashes/whitespace)
    const ci = sourceColumns.find((col) => {
      const colName = (
        col.headerName ||
        col.field ||
        col.name ||
        col.label ||
        col
      ).toString();
      return normalize(colName) === varLower;
    });

    if (ci) {
      mapping[variable] = (
        ci.field ||
        ci.headerName ||
        ci.name ||
        ci.label ||
        ci
      ).toString();
      continue;
    }

    // Partial match — variable name is contained in column name or vice versa
    const partial = sourceColumns.find((col) => {
      const colName = normalize(
        col.headerName || col.field || col.name || col.label || col,
      );
      return colName.includes(varLower) || varLower.includes(colName);
    });

    if (partial) {
      mapping[variable] = (
        partial.field ||
        partial.headerName ||
        partial.name ||
        partial.label ||
        partial
      ).toString();
    }
  }

  return mapping;
}

const EvalPickerConfig = ({ evalData, onBack, onSave, isSaving }) => {
  // Only clear a seeded Turing model once denial is *confirmed* (capabilities
  // loaded AND not allowed). Doing it in the useState initializer below would
  // wipe a legitimate selection at mount, before the fetch resolves, and never
  // restore it for entitled users.
  const { locked: fagiLocked, isLoading: capabilitiesLoading } =
    useFeatureLocked(CAPABILITY.TURING_MODELS);
  const fagiModelsDenied = fagiLocked && !capabilitiesLoading;
  const {
    sourceColumns,
    excludeModels,
    onSourceColumnSearchChange,
    sourceColumnInventoryControls,
  } = useEvalPickerContext();
  const normalizedEvalData = useMemo(
    () => normalizeEvalPickerEval(evalData),
    [evalData],
  );

  // Extract required variables from eval template
  const variables = useMemo(() => {
    const keys = normalizedEvalData?.requiredKeys || [];
    return [...new Set(keys)];
  }, [normalizedEvalData]);

  // Column options for mapping dropdowns
  const columnOptions = useMemo(() => {
    if (!sourceColumns?.length) return [];
    return sourceColumns.map((col) => {
      if (typeof col === "string") return { label: col, value: col };
      return {
        label:
          col.headerName || col.field || col.name || col.label || col.id || "",
        value:
          col.field || col.headerName || col.name || col.label || col.id || "",
      };
    });
  }, [sourceColumns]);

  // State
  const [evalName, setEvalName] = useState(() => {
    return `${getEvalBaseName(normalizedEvalData)}_${format(new Date(), "dd_MMM_yyyy")}`;
  });
  const effectiveConfig = useMemo(
    () => ({
      ...(evalData?.config || {}),
      ...(evalData?.config?.run_config || {}),
      ...(evalData?.run_config || evalData?.runConfig || {}),
    }),
    [evalData],
  );
  const [model, setModel] = useState(
    () =>
      effectiveConfig.model || normalizedEvalData?.model || DEFAULT_EVAL_MODEL,
  );
  const [decisionMapping, setDecisionMapping] = useState(
    () => effectiveConfig.jev_mapping || effectiveConfig.jevMapping || {},
  );
  const [agentMode, setAgentMode] = useState(
    () => effectiveConfig.agent_mode || "agent",
  );
  const outputType = normalizeDecisionOutput(
    effectiveConfig.output_type ??
      normalizedEvalData?.outputType ??
      effectiveConfig.output,
  );
  const choiceScores = useMemo(
    () =>
      effectiveConfig.choice_scores || normalizedEvalData?.choiceScores || {},
    [effectiveConfig, normalizedEvalData],
  );
  const decision = useDecisionBinding({
    model,
    evalType: normalizedEvalData?.evalType,
    outputType,
    choiceScores,
    mapping: decisionMapping,
    config: {
      ...effectiveConfig,
      agent_mode:
        normalizedEvalData?.evalType === "agent" ? agentMode : undefined,
    },
    multiChoice:
      effectiveConfig.multi_choice || normalizedEvalData?.multiChoice,
    messages: effectiveConfig.messages || [],
    inputDataTypes: evalData?.input_data_types,
    isComposite: normalizedEvalData?.templateType === "composite",
  });
  // Drop a seeded Turing model only after denial is confirmed, so entitled
  // users keep their selection through the capabilities fetch.
  useEffect(() => {
    if (fagiModelsDenied && FAGI_MODEL_VALUES.has(model)) setModel("");
  }, [fagiModelsDenied, model]);
  const touchedVariablesRef = useRef(new Set());
  const [mapping, setMapping] = useState(() =>
    autoMapVariables(variables, sourceColumns),
  );

  // Fill in unmapped, untouched variables when source columns load or refresh
  useEffect(() => {
    if (sourceColumns?.length > 0 && variables.length > 0) {
      setMapping((prev) => {
        const auto = autoMapVariables(variables, sourceColumns);
        let changed = false;
        const next = { ...prev };
        for (const variable of variables) {
          if (touchedVariablesRef.current.has(variable)) continue;
          if (!next[variable] && auto[variable]) {
            next[variable] = auto[variable];
            changed = true;
          }
        }
        return changed ? next : prev;
      });
    }
  }, [sourceColumns, variables]);

  const handleMappingChange = useCallback((variable, value) => {
    touchedVariablesRef.current.add(variable);
    setMapping((prev) =>
      prev[variable] === value ? prev : { ...prev, [variable]: value },
    );
  }, []);

  const unmappedCount = variables.filter((v) => !mapping[v]).length;

  const handleSave = useCallback(() => {
    if (decision.blockedReason) return;
    const templateId =
      evalData?.templateId || evalData?.template_id || evalData?.id;
    const evalConfig = {
      templateId,
      evalTemplateId: templateId,
      name: evalName,
      model,
      mapping,
      evalTemplate: normalizedEvalData,
      evalType: normalizedEvalData?.evalType,
      templateType: normalizedEvalData?.templateType,
      outputType: normalizedEvalData?.outputType,
      config: decision.active
        ? {
            ...effectiveConfig,
            model,
            ...decision.payload,
            run_config: {
              ...(effectiveConfig.run_config || {}),
              model,
              agent_mode: agentMode,
              ...decision.payload,
            },
          }
        : normalizedEvalData?.config,
      ...decision.payload,
    };
    onSave(evalConfig);
  }, [
    evalData,
    normalizedEvalData,
    evalName,
    model,
    mapping,
    onSave,
    effectiveConfig,
    decision.active,
    decision.payload,
    decision.blockedReason,
    agentMode,
  ]);

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflow: "hidden",
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          pb: 2,
        }}
      >
        <IconButton size="small" onClick={onBack} sx={{ p: 0.5 }}>
          <Iconify icon="solar:arrow-left-linear" width={18} />
        </IconButton>
        <Typography variant="subtitle1" fontWeight={600}>
          Configure Evaluation
        </Typography>
      </Box>

      <Divider />

      {/* Config Form */}
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          py: 2,
          display: "flex",
          flexDirection: "column",
          gap: 2,
        }}
      >
        {/* Eval Name */}
        <Box>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ mb: 0.5, display: "block" }}
          >
            Evaluation Name
          </Typography>
          <TextField
            size="small"
            fullWidth
            value={evalName}
            onChange={(e) => setEvalName(e.target.value)}
            placeholder="Enter evaluation name"
            sx={{ "& .MuiInputBase-root": { fontSize: "11px" } }}
          />
        </Box>

        {/* Model Selector */}
        {normalizedEvalData?.evalType !== "code" && (
          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mb: 0.5, display: "block" }}
            >
              Model
            </Typography>
            <ModelSelector
              model={model}
              onModelChange={setModel}
              outputType={outputType}
              choiceCount={Object.keys(choiceScores).length}
              mode={agentMode}
              onModeChange={setAgentMode}
              showMode={false}
              showPlus={false}
              excludeModels={excludeModels}
            />
          </Box>
        )}

        {decision.active && (
          <JevOutputConfig
            outputType={outputType}
            choiceScores={choiceScores}
            mapping={decisionMapping}
            onChange={setDecisionMapping}
            errors={decision.errors}
            locked={decision.locked}
            modelLabel={decision.label}
            hasExtraMessages={hasExtraJevMessages(
              effectiveConfig.messages || [],
            )}
          />
        )}

        {/* Variable Mapping */}
        {variables.length > 0 && (
          <Box>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                mb: 1,
              }}
            >
              <Typography variant="caption" color="text.secondary">
                Variable Mapping
              </Typography>
              {unmappedCount > 0 && (
                <Chip
                  label={`${unmappedCount} unmapped`}
                  size="small"
                  color="warning"
                  variant="outlined"
                />
              )}
            </Box>

            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                gap: 1.5,
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              {sourceColumnInventoryControls}
              {variables.map((variable) => (
                <Box
                  key={variable}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1.5,
                  }}
                >
                  <Box
                    sx={{
                      minWidth: 130,
                      display: "flex",
                      alignItems: "center",
                      gap: 0.5,
                    }}
                  >
                    <Typography
                      variant="body2"
                      sx={{
                        fontSize: "11px",
                        fontFamily: "monospace",
                        color: "primary.main",
                      }}
                    >
                      {`{{${variable}}}`}
                    </Typography>
                  </Box>

                  <Iconify
                    icon="solar:arrow-right-linear"
                    width={13}
                    sx={{ color: "text.disabled", flexShrink: 0 }}
                  />

                  {columnOptions.length > 0 ? (
                    <Autocomplete
                      freeSolo
                      selectOnFocus
                      handleHomeEndKeys
                      size="small"
                      options={columnOptions}
                      value={
                        columnOptions.find(
                          ({ value }) => value === mapping[variable],
                        ) ||
                        mapping[variable] ||
                        null
                      }
                      getOptionLabel={(option) =>
                        typeof option === "string"
                          ? option
                          : option?.label || ""
                      }
                      isOptionEqualToValue={(option, value) =>
                        option.value ===
                        (typeof value === "string" ? value : value?.value)
                      }
                      onChange={(_event, option) => {
                        const value =
                          typeof option === "string"
                            ? option
                            : option?.value || "";
                        handleMappingChange(variable, value);
                        onSourceColumnSearchChange?.(value);
                      }}
                      onInputChange={(_event, value, reason) => {
                        if (reason === "input" || reason === "clear") {
                          handleMappingChange(variable, value);
                          onSourceColumnSearchChange?.(value);
                        }
                      }}
                      onClose={() => onSourceColumnSearchChange?.("")}
                      sx={{
                        flex: 1,
                        fontSize: "11px",
                        "& .MuiInputBase-input": { py: "5.5px !important" },
                      }}
                      renderInput={(params) => (
                        <TextField
                          {...params}
                          fullWidth
                          placeholder="Select or enter column..."
                        />
                      )}
                    />
                  ) : (
                    <TextField
                      size="small"
                      fullWidth
                      value={mapping[variable] || ""}
                      onChange={(e) => {
                        handleMappingChange(variable, e.target.value);
                        onSourceColumnSearchChange?.(e.target.value);
                      }}
                      onBlur={() => onSourceColumnSearchChange?.("")}
                      placeholder="Enter column name..."
                      sx={{
                        "& .MuiInputBase-root": { fontSize: "11px" },
                        "& .MuiInputBase-input": { py: 0.75 },
                      }}
                    />
                  )}
                </Box>
              ))}
            </Box>
          </Box>
        )}

        {/* Eval info summary */}
        <Box
          sx={{
            p: 1.5,
            borderRadius: 1,
            bgcolor: "action.hover",
          }}
        >
          <Typography
            variant="caption"
            color="text.secondary"
            fontWeight={600}
            sx={{ mb: 0.5, display: "block" }}
          >
            Evaluation Summary
          </Typography>
          <Typography variant="body2" sx={{ fontSize: "11px" }}>
            {evalData?.name} ({evalData?.eval_type || "LLM"} eval,{" "}
            {evalData?.output_type || "pass_fail"} output)
          </Typography>
          {evalData?.description && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mt: 0.5, display: "block" }}
            >
              {evalData.description}
            </Typography>
          )}
        </Box>
      </Box>

      {/* Actions */}
      <Divider />
      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          gap: 1,
          pt: 2,
        }}
      >
        <Button
          variant="outlined"
          size="small"
          onClick={onBack}
          sx={{ minWidth: 80 }}
        >
          Back
        </Button>
        <Tooltip
          title={
            decision.blockedReason ||
            (unmappedCount > 0
              ? `Map all ${unmappedCount} required variable(s) before adding`
              : "")
          }
        >
          <span>
            <LoadingButton
              variant="contained"
              size="small"
              onClick={handleSave}
              loading={isSaving}
              disabled={unmappedCount > 0 || Boolean(decision.blockedReason)}
              sx={{ minWidth: 140 }}
            >
              Add Evaluation
            </LoadingButton>
          </span>
        </Tooltip>
      </Box>
    </Box>
  );
};

EvalPickerConfig.propTypes = {
  evalData: PropTypes.object.isRequired,
  onBack: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
  isSaving: PropTypes.bool,
};

export default EvalPickerConfig;
