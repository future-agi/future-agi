import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Chip,
  FormControlLabel,
  Stack,
  Switch,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import {
  DEFAULT_DISPLAY_TEMPLATE,
  renderTraceWithTemplate,
  validateDisplayTemplate,
} from "./traceDisplayTemplate";

const parseFieldsText = (text) =>
  text
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);

export const DisplayTemplateEditor = ({ value, onChange, sampleTrace }) => {
  const draft = value || DEFAULT_DISPLAY_TEMPLATE;
  const enabled = Boolean(draft.enabled);
  const mode = draft.mode || "template";
  const savedFieldsText = Array.isArray(draft.fields)
    ? draft.fields.join(", ")
    : "";
  // Show the text as typed while it still names the same fields: drawing the
  // cleaned list instead removes a comma typed at the end.
  const [typedFieldsText, setTypedFieldsText] = useState(savedFieldsText);
  const fieldsText =
    parseFieldsText(typedFieldsText).join(", ") === savedFieldsText
      ? typedFieldsText
      : savedFieldsText;

  const validation = useMemo(
    () => (enabled ? validateDisplayTemplate(draft) : { valid: true, error: null }),
    [draft, enabled],
  );

  const preview = useMemo(() => {
    if (!enabled) return null;
    return renderTraceWithTemplate(sampleTrace || {}, draft);
  }, [draft, enabled, sampleTrace]);

  const patch = (updates) => {
    onChange({
      ...DEFAULT_DISPLAY_TEMPLATE,
      ...draft,
      ...updates,
    });
  };

  return (
    <Box
      data-testid="display-template-editor"
      sx={{
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <FormControlLabel
        control={
          <Switch
            size="small"
            checked={enabled}
            onChange={(e) => patch({ enabled: e.target.checked })}
            inputProps={{ "aria-label": "Custom trace display template" }}
          />
        }
        label={
          <Typography variant="body2" fontWeight={600}>
            Custom trace display template
          </Typography>
        }
      />

      {enabled && (
        <Stack spacing={1.5} sx={{ mt: 1.25 }}>
          <Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", mb: 0.5 }}
            >
              Renderer mode
            </Typography>
            <ToggleButtonGroup
              size="small"
              exclusive
              value={mode}
              onChange={(_e, nextMode) => {
                if (nextMode) patch({ mode: nextMode });
              }}
              aria-label="Display template mode"
            >
              <ToggleButton value="template">Template</ToggleButton>
              <ToggleButton value="structured">Structured fields</ToggleButton>
              <ToggleButton value="raw">Raw trace</ToggleButton>
            </ToggleButtonGroup>
          </Box>

          {mode === "template" && (
            <TextField
              label="Display template"
              size="small"
              multiline
              minRows={2}
              fullWidth
              value={draft.template ?? ""}
              onChange={(e) => patch({ template: e.target.value })}
              placeholder="{{name}} — {{input}} -> {{output}}"
              error={!validation.valid}
              helperText={
                !validation.valid
                  ? validation.error
                  : "Use {{field}} placeholders such as {{name}}, {{status}}, {{model}}, {{input}}, {{output}}, {{latency}}."
              }
            />
          )}

          {mode === "structured" && (
            <TextField
              label="Trace fields"
              size="small"
              fullWidth
              value={fieldsText}
              onChange={(e) => {
                setTypedFieldsText(e.target.value);
                patch({ fields: parseFieldsText(e.target.value) });
              }}
              placeholder="name, status, model, input, output"
              error={!validation.valid}
              helperText={
                !validation.valid
                  ? validation.error
                  : "Comma-separated trace field paths to display."
              }
            />
          )}

          <Stack direction="row" spacing={1}>
            <TextField
              label="Match field (optional)"
              size="small"
              fullWidth
              value={draft.match_field ?? ""}
              onChange={(e) => patch({ match_field: e.target.value })}
              placeholder="e.g. name or status"
            />
            <TextField
              label="Match value (optional)"
              size="small"
              fullWidth
              value={draft.match_value ?? ""}
              onChange={(e) => patch({ match_value: e.target.value })}
              placeholder="e.g. chat"
            />
          </Stack>

          <Box
            data-testid="display-template-preview"
            sx={{
              p: 1.25,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              sx={{ mb: 0.5 }}
            >
              <Typography variant="caption" fontWeight={600} color="text.secondary">
                Preview (current trace data)
              </Typography>
              {preview?.usedFallback && (
                <Chip
                  size="small"
                  color="warning"
                  variant="outlined"
                  label="Raw trace fallback"
                />
              )}
            </Stack>
            {!sampleTrace ? (
              <Typography variant="caption" color="text.secondary">
                No trace loaded yet. Preview will populate once trace rows load.
              </Typography>
            ) : preview?.mode === "structured" || (mode === "structured" && !preview?.usedFallback && preview?.items?.length > 0) ? (
              <Stack direction="row" flexWrap="wrap" gap={0.75}>
                {preview.items.map((item) => (
                  <Chip
                    key={`${item.label}:${item.value}`}
                    size="small"
                    variant="outlined"
                    label={`${item.label}: ${item.value}`}
                  />
                ))}
              </Stack>
            ) : (
              <Typography
                variant="body2"
                sx={{
                  fontFamily: "monospace",
                  fontSize: 12,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                }}
              >
                {preview?.rendered}
              </Typography>
            )}
          </Box>
        </Stack>
      )}
    </Box>
  );
};

DisplayTemplateEditor.propTypes = {
  value: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  sampleTrace: PropTypes.object,
};

export const TraceTemplateCell = ({ data, displayTemplate }) => {
  const result = useMemo(
    () => renderTraceWithTemplate(data, displayTemplate),
    [data, displayTemplate],
  );

  return (
    <Box
      data-testid="trace-list-template-cell"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.75,
        width: "100%",
        overflow: "hidden",
      }}
    >
      {result.usedFallback && (
        <Chip
          size="small"
          variant="outlined"
          color="default"
          label="Raw"
          sx={{ flexShrink: 0 }}
        />
      )}
      <Typography
        variant="body2"
        noWrap
        title={result.rendered}
        sx={{ fontSize: 12, overflow: "hidden", textOverflow: "ellipsis" }}
      >
        {result.rendered}
      </Typography>
    </Box>
  );
};

TraceTemplateCell.propTypes = {
  data: PropTypes.object,
  displayTemplate: PropTypes.object,
};

export const TraceCustomDisplayCard = ({ traceData, displayTemplate }) => {
  const result = useMemo(
    () => renderTraceWithTemplate(traceData, displayTemplate),
    [traceData, displayTemplate],
  );

  if (!displayTemplate || displayTemplate.enabled === false) {
    return null;
  }

  const isStructured =
    displayTemplate.mode === "structured" &&
    !result.usedFallback &&
    result.items.length > 0;

  return (
    <Box
      data-testid="trace-detail-custom-display"
      sx={{
        mx: 1.5,
        mt: 1,
        mb: 0.5,
        p: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        flexShrink: 0,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ mb: 0.5 }}
      >
        <Typography variant="caption" fontWeight={600} color="text.secondary">
          Saved view custom display
        </Typography>
        {result.usedFallback && (
          <Chip
            size="small"
            color="warning"
            variant="outlined"
            label="Raw trace fallback"
            data-testid="trace-detail-template-fallback"
          />
        )}
      </Stack>

      {result.usedFallback ? (
        <Alert severity="info" sx={{ py: 0.25, px: 1 }}>
          <Typography
            variant="body2"
            sx={{ fontFamily: "monospace", fontSize: 12, wordBreak: "break-word" }}
          >
            {result.rawFallback}
          </Typography>
        </Alert>
      ) : isStructured ? (
        <Stack direction="row" flexWrap="wrap" gap={0.75}>
          {result.items.map((item) => (
            <Chip
              key={`${item.label}:${item.value}`}
              size="small"
              variant="outlined"
              label={`${item.label}: ${item.value}`}
            />
          ))}
        </Stack>
      ) : (
        <Typography
          variant="body2"
          sx={{
            fontFamily: "monospace",
            fontSize: 12,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {result.rendered}
        </Typography>
      )}
    </Box>
  );
};

TraceCustomDisplayCard.propTypes = {
  traceData: PropTypes.object,
  displayTemplate: PropTypes.object,
};
