import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Slider,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

export const PROMPT_OUTPUT_TYPES = [
  { value: "pass_fail", label: "Pass / Fail" },
  { value: "score", label: "Score (0–1)" },
  { value: "categorical", label: "Categorical" },
  { value: "json", label: "Structured JSON" },
];

/**
 * Normalize backend output_type tokens into editor output formats.
 */
export function normalizeOutputTypeForEditor(raw) {
  const val = String(raw || "pass_fail").toLowerCase();
  if (val === "percentage" || val === "score" || val === "scoring") return "score";
  if (val === "deterministic" || val === "categorical" || val === "choices") {
    return "categorical";
  }
  if (val === "json") return "json";
  return "pass_fail";
}

/**
 * Validate judge prompt & output controls cleanly before save.
 */
export function validatePromptOutputConfig({
  systemPrompt = "",
  outputType = "pass_fail",
  passThreshold = 0.5,
  temperature = 0,
  maxTokens = 1024,
  jsonSchema = "",
} = {}) {
  const errors = {};
  if (passThreshold != null && passThreshold !== "") {
    const t = Number(passThreshold);
    if (!Number.isFinite(t) || t < 0 || t > 1) {
      errors.passThreshold = "Pass threshold must be between 0 and 1";
    }
  }
  if (temperature != null && temperature !== "") {
    const temp = Number(temperature);
    if (!Number.isFinite(temp) || temp < 0 || temp > 2) {
      errors.temperature = "Temperature must be between 0 and 2";
    }
  }
  if (maxTokens != null && maxTokens !== "") {
    const mt = Number(maxTokens);
    if (!Number.isFinite(mt) || !Number.isInteger(mt) || mt < 1 || mt > 32768) {
      errors.maxTokens = "Max tokens must be between 1 and 32768";
    }
  }
  if (outputType === "json" && typeof jsonSchema === "string" && jsonSchema.trim()) {
    try {
      const parsed = JSON.parse(jsonSchema);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        errors.jsonSchema = "JSON schema must be a JSON object";
      }
    } catch {
      errors.jsonSchema = "JSON schema must be valid JSON";
    }
  }
  if (systemPrompt != null && typeof systemPrompt !== "string") {
    errors.systemPrompt = "Judge instructions must be text";
  }
  return errors;
}

/**
 * Build the persisted config payload for judge prompt, output format,
 * pass threshold, temperature, and max tokens.
 */
export function buildPromptOutputPayload({
  systemPrompt,
  outputType,
  passThreshold,
  temperature,
  maxTokens,
  jsonSchema,
} = {}) {
  const payload = {};
  if (typeof systemPrompt === "string") {
    payload.instructions = systemPrompt;
  }
  if (outputType) {
    payload.output_type = outputType;
  }
  if (passThreshold != null && passThreshold !== "") {
    const t = Number(passThreshold);
    if (Number.isFinite(t)) payload.pass_threshold = t;
  }
  if (temperature != null && temperature !== "") {
    const temp = Number(temperature);
    if (Number.isFinite(temp)) payload.temperature = temp;
  }
  if (maxTokens != null && maxTokens !== "") {
    const mt = Number(maxTokens);
    if (Number.isFinite(mt)) payload.max_tokens = Math.round(mt);
  }
  if (outputType === "json" && jsonSchema) {
    if (typeof jsonSchema === "string" && jsonSchema.trim()) {
      try {
        payload.json_schema = JSON.parse(jsonSchema);
      } catch {
        // Keep invalid schema out of persisted payload.
      }
    } else if (typeof jsonSchema === "object") {
      payload.json_schema = jsonSchema;
    }
  }
  return payload;
}

/**
 * Judge Prompt & Output Controls for evaluator authoring.
 *
 * Exposes editable system instructions, output format (`pass_fail`, `score`,
 * `categorical`, `json`), pass threshold, and model generation controls
 * (`temperature`, `max_tokens`). Can also be embedded in `compact` mode inside
 * `EvalDetailPage` / `EvalCreatePage` alongside existing prompt/output editors
 * without duplicating conflicting radio controls.
 */
const PromptOutputControls = ({
  systemPrompt = "",
  onSystemPromptChange,
  outputType = "pass_fail",
  onOutputTypeChange,
  outputTypeLocked = false,
  passThreshold = 0.5,
  onPassThresholdChange,
  temperature = "",
  onTemperatureChange,
  maxTokens = "",
  onMaxTokensChange,
  jsonSchema = "",
  onJsonSchemaChange,
  disabled = false,
  showPromptInput = true,
  showOutputTypeSelector = true,
  showThresholdControl = true,
}) => {
  const errors = validatePromptOutputConfig({
    systemPrompt,
    outputType,
    passThreshold,
    temperature,
    maxTokens,
    jsonSchema,
  });

  const numericThreshold =
    passThreshold != null && passThreshold !== "" && Number.isFinite(Number(passThreshold))
      ? Math.min(1, Math.max(0, Number(passThreshold)))
      : 0.5;

  return (
    <Box
      data-testid="prompt-output-controls"
      sx={{
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
      }}
    >
      <Box>
        <Typography variant="body2" fontWeight={600}>
          Judge Prompt &amp; Output Controls
        </Typography>
        <Typography variant="caption" color="text.secondary">
          Configure judge instructions, output schema, pass threshold, and decoding parameters.
        </Typography>
      </Box>

      {showPromptInput && (
        <TextField
          size="small"
          fullWidth
          multiline
          minRows={3}
          label="Judge system instructions"
          placeholder="Describe scoring criteria and edge cases for the judge..."
          value={systemPrompt}
          disabled={disabled}
          error={Boolean(errors.systemPrompt)}
          helperText={errors.systemPrompt}
          onChange={(e) => onSystemPromptChange?.(e.target.value)}
        />
      )}

      {showOutputTypeSelector && (
        <TextField
          select
          SelectProps={{ native: true }}
          size="small"
          fullWidth
          label="Output format"
          value={outputType}
          disabled={disabled || outputTypeLocked}
          InputLabelProps={{ shrink: true }}
          onChange={(e) => onOutputTypeChange?.(e.target.value)}
        >
          {PROMPT_OUTPUT_TYPES.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </TextField>
      )}

      {outputType === "json" && (
        <TextField
          size="small"
          fullWidth
          multiline
          minRows={2}
          label="JSON output schema"
          placeholder='{"type":"object","properties":{"verdict":{"type":"string"}}}'
          value={
            typeof jsonSchema === "string"
              ? jsonSchema
              : jsonSchema
                ? JSON.stringify(jsonSchema)
                : ""
          }
          disabled={disabled}
          error={Boolean(errors.jsonSchema)}
          helperText={
            errors.jsonSchema ||
            "Provide a valid JSON Schema object for structured judge responses."
          }
          onChange={(e) => onJsonSchemaChange?.(e.target.value)}
        />
      )}

      {showThresholdControl && (
        <Box>
          <Stack direction="row" spacing={1.5} alignItems="center">
            <Box sx={{ flex: 1 }}>
              <Typography variant="caption" fontWeight={600} display="block">
                Pass threshold ({Math.round(numericThreshold * 100)}%)
              </Typography>
              <Slider
                size="small"
                min={0}
                max={1}
                step={0.05}
                value={numericThreshold}
                disabled={disabled}
                aria-label="Pass threshold slider"
                onChange={(_, val) =>
                  onPassThresholdChange?.(Number(val))
                }
              />
            </Box>
            <TextField
              size="small"
              type="number"
              label="Pass threshold"
              inputProps={{ min: 0, max: 1, step: 0.05 }}
              value={passThreshold ?? ""}
              disabled={disabled}
              error={Boolean(errors.passThreshold)}
              helperText={errors.passThreshold}
              onChange={(e) =>
                onPassThresholdChange?.(
                  e.target.value === "" ? "" : parseFloat(e.target.value),
                )
              }
              sx={{ width: 130 }}
            />
          </Stack>
        </Box>
      )}

      <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
        <TextField
          size="small"
          type="number"
          fullWidth
          label="Temperature"
          placeholder="Default (0.0)"
          inputProps={{ min: 0, max: 2, step: 0.1 }}
          value={temperature ?? ""}
          disabled={disabled}
          error={Boolean(errors.temperature)}
          helperText={errors.temperature || "0 = deterministic, up to 2.0"}
          onChange={(e) =>
            onTemperatureChange?.(
              e.target.value === "" ? null : parseFloat(e.target.value),
            )
          }
        />
        <TextField
          size="small"
          type="number"
          fullWidth
          label="Max tokens"
          placeholder="Default (1024)"
          inputProps={{ min: 1, max: 32768, step: 64 }}
          value={maxTokens ?? ""}
          disabled={disabled}
          error={Boolean(errors.maxTokens)}
          helperText={errors.maxTokens || "Maximum judge response tokens"}
          onChange={(e) =>
            onMaxTokensChange?.(
              e.target.value === "" ? null : parseInt(e.target.value, 10),
            )
          }
        />
      </Stack>
    </Box>
  );
};

PromptOutputControls.propTypes = {
  systemPrompt: PropTypes.string,
  onSystemPromptChange: PropTypes.func,
  outputType: PropTypes.string,
  onOutputTypeChange: PropTypes.func,
  outputTypeLocked: PropTypes.bool,
  passThreshold: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  onPassThresholdChange: PropTypes.func,
  temperature: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  onTemperatureChange: PropTypes.func,
  maxTokens: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  onMaxTokensChange: PropTypes.func,
  jsonSchema: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  onJsonSchemaChange: PropTypes.func,
  disabled: PropTypes.bool,
  showPromptInput: PropTypes.bool,
  showOutputTypeSelector: PropTypes.bool,
  showThresholdControl: PropTypes.bool,
};

export default PromptOutputControls;
