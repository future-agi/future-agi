import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
/* eslint-disable react/prop-types */
import React, { useState } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  MenuItem,
  IconButton,
  Button,
  Divider,
  Accordion,
  AccordionSummary,
  AccordionDetails,
  Autocomplete,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { FIELD_ROW_KEEP, fieldRowSx } from "../components/frame/fieldRow";
import { useTyped } from "./typedEntries";

// What each override does on the gateway (modeldb/orgdb, the cost and
// validation plugins, auto, /v1/models, /v1/capabilities, /v1/count_tokens).
// Change them together.
// Each help names managed models only on a deployment that offers them.
const limitsHelp = (managedOffered) =>
  `A request asking for more output than Max output tokens is refused (400 max_tokens_exceeds_limit); one that sets no max_tokens is sent with that limit. An estimated input above Max input tokens is refused (413 input_too_large).${managedOffered ? " Limits apply to Future AGI models too." : ""}`;
const pricingHelp = (managedOffered) =>
  `Prices calls made with your own provider keys. A Cost Tracking custom price for the same model wins over these; a blank field keeps the model database's price.${managedOffered ? " Future AGI models are always billed at their catalog price." : ""}`;
const CAPABILITIES_HELP =
  "Off refuses a request that uses the capability (400 model_capability_error). On allows it even where the model database says the model lacks it. Default keeps the model database's value. Prompt caching only changes what /v1/models and /v1/capabilities report.";

// A capability override is three-state: unset (the model database's value),
// on or off.
const CAPABILITY_STATES = [
  { value: "default", label: "Default" },
  { value: "on", label: "On" },
  { value: "off", label: "Off" },
];

const capabilityState = (v) => {
  if (v === true) return "on";
  if (v === false) return "off";
  return "default";
};

const CAPABILITY_FIELDS = [
  { key: "function_calling", label: "Function calling" },
  { key: "parallel_tool_calls", label: "Parallel tool calls" },
  { key: "vision", label: "Vision" },
  { key: "audio_input", label: "Audio input" },
  { key: "audio_output", label: "Audio output" },
  { key: "pdf_input", label: "PDF Input" },
  { key: "streaming", label: "Streaming" },
  { key: "response_schema", label: "Response schema" },
  { key: "system_messages", label: "System messages" },
  { key: "prompt_caching", label: "Prompt caching" },
  { key: "reasoning", label: "Reasoning" },
];

// `managedOffered` false: the deployment offers no managed models, so no
// limit or price is explained for them.
const ModelDatabaseConfigTab = ({
  modelDatabase,
  onChange,
  managedOffered = true,
  // What is typed and not added yet (typedEntries.js), kept by the editor.
  typed: editorTyped = undefined,
  onTypedChange = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const config = modelDatabase || {};
  const overrides = config.overrides || {};
  const [typed, type] = useTyped(editorTyped, onTypedChange);
  const newModelId = typed.override ?? "";
  // Overrides start collapsed; one just added opens so it can be filled in.
  const [addedModelId, setAddedModelId] = useState(null);

  const updateOverrides = (newOverrides) => {
    onChange({ ...config, overrides: newOverrides });
  };

  const addModel = () => {
    const id = newModelId.trim();
    if (!id || overrides[id]) return;
    updateOverrides({ ...overrides, [id]: {} });
    setAddedModelId(id);
    type({ override: "" });
  };

  const removeModel = (modelId) => {
    requestRemoval(`Model override ${modelId}`, () => {
      const updated = { ...overrides };
      delete updated[modelId];
      updateOverrides(updated);
    });
  };

  const updateModel = (modelId, field, value) => {
    const current = overrides[modelId] || {};
    updateOverrides({
      ...overrides,
      [modelId]: { ...current, [field]: value },
    });
  };

  const updatePricing = (modelId, field, value) => {
    const current = overrides[modelId] || {};
    const pricing = current.pricing || {};
    updateOverrides({
      ...overrides,
      [modelId]: {
        ...current,
        pricing: {
          ...pricing,
          [field]: value === "" ? undefined : Number(value),
        },
      },
    });
  };

  // state is "default" (remove the override), "on" or "off".
  const updateCapability = (modelId, field, state) => {
    const current = overrides[modelId] || {};
    const capabilities = { ...(current.capabilities || {}) };
    if (state === "default") delete capabilities[field];
    else capabilities[field] = state === "on";
    updateOverrides({
      ...overrides,
      [modelId]: { ...current, capabilities },
    });
  };

  const modelIds = Object.keys(overrides);

  return (
    <Box>
      {confirmation}
      <Typography variant="m3" component="h3" sx={{ mb: 1 }}>
        Model database overrides
      </Typography>

      <Typography
        variant="s1"
        color="text.secondary"
        component="p"
        sx={{ mb: 2 }}
      >
        Override model metadata (token limits, pricing, capabilities) for this
        organization&apos;s requests. Overrides are merged on top of the
        gateway&apos;s model database: a field you leave blank keeps its value.{" "}
        {managedOffered
          ? "Prices: a Cost Tracking custom price wins over these, and Future AGI models stay on their catalog price."
          : "Prices: a Cost Tracking custom price wins over these."}
      </Typography>

      {/* Add model */}
      <Box sx={{ mb: 3 }}>
        <Stack direction="row" spacing={1} alignItems="center" sx={fieldRowSx}>
          {/* It empties its text without an event when it mounts: what was
              typed before a change of tab stays. */}
          <Autocomplete
            className={FIELD_ROW_KEEP}
            freeSolo
            options={availableModels.filter((m) => !overrides[m])}
            inputValue={newModelId}
            onInputChange={(e, val) => e && type({ override: val })}
            onChange={(_, val) => {
              if (val) {
                type({ override: val });
              }
            }}
            renderInput={(params) => (
              <TextField
                {...params}
                size="small"
                label="Add model override"
                placeholder="Model ID (e.g. gpt-5.2, claude-sonnet-4-6)"
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addModel();
                  }
                }}
              />
            )}
            sx={{ flex: 1 }}
          />
          <Button
            size="small"
            variant="outlined"
            onClick={addModel}
            disabled={!newModelId.trim() || !!overrides[newModelId.trim()]}
          >
            Add override
          </Button>
        </Stack>
      </Box>

      {/* Model override cards */}
      {modelIds.length === 0 && (
        <Typography variant="s1" color="text.secondary">
          No model overrides configured. Add a model above to customize its
          metadata for this organization.
        </Typography>
      )}

      {modelIds.map((modelId) => {
        const ov = overrides[modelId] || {};
        const pricing = ov.pricing || {};
        const capabilities = ov.capabilities || {};

        return (
          <Accordion
            key={modelId}
            defaultExpanded={modelId === addedModelId}
            sx={{ mb: 1 }}
          >
            <AccordionSummary
              expandIcon={<Icon icon="solar:alt-arrow-down-linear" />}
            >
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                sx={{ flex: 1 }}
              >
                <Typography variant="m3">{modelId}</Typography>
                <Box sx={{ flex: 1 }} />
                <IconButton
                  size="small"
                  aria-label={`Remove model override ${modelId}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    removeModel(modelId);
                  }}
                >
                  <Icon icon="solar:trash-bin-trash-linear" width={16} />
                </IconButton>
              </Stack>
            </AccordionSummary>
            <AccordionDetails>
              <Stack spacing={2}>
                {/* Token limits */}
                <Typography variant="m3" component="h4">
                  Token limits
                </Typography>
                <Typography variant="s3" color="text.secondary">
                  {limitsHelp(managedOffered)}
                </Typography>
                <Stack direction="row" spacing={2}>
                  <TextField
                    size="small"
                    type="number"
                    label="Max input tokens"
                    value={ov.max_input_tokens ?? ""}
                    onChange={(e) =>
                      updateModel(
                        modelId,
                        "max_input_tokens",
                        e.target.value === ""
                          ? undefined
                          : Number(e.target.value),
                      )
                    }
                    sx={{ width: 200 }}
                  />
                  <TextField
                    size="small"
                    type="number"
                    label="Max output tokens"
                    value={ov.max_output_tokens ?? ""}
                    onChange={(e) =>
                      updateModel(
                        modelId,
                        "max_output_tokens",
                        e.target.value === ""
                          ? undefined
                          : Number(e.target.value),
                      )
                    }
                    sx={{ width: 200 }}
                  />
                </Stack>

                <Divider />

                {/* Pricing */}
                <Typography variant="m3" component="h4">
                  Pricing (USD per token)
                </Typography>
                <Typography variant="s3" color="text.secondary">
                  {pricingHelp(managedOffered)}
                </Typography>
                <Stack direction="row" spacing={2} flexWrap="wrap" useFlexGap>
                  <TextField
                    size="small"
                    type="number"
                    label="Input per token"
                    value={pricing.input_per_token ?? ""}
                    onChange={(e) =>
                      updatePricing(modelId, "input_per_token", e.target.value)
                    }
                    inputProps={{ step: 0.000001 }}
                    sx={{ width: 180 }}
                  />
                  <TextField
                    size="small"
                    type="number"
                    label="Output per token"
                    value={pricing.output_per_token ?? ""}
                    onChange={(e) =>
                      updatePricing(modelId, "output_per_token", e.target.value)
                    }
                    inputProps={{ step: 0.000001 }}
                    sx={{ width: 180 }}
                  />
                  <TextField
                    size="small"
                    type="number"
                    label="Cached input per token"
                    value={pricing.cached_input_per_token ?? ""}
                    onChange={(e) =>
                      updatePricing(
                        modelId,
                        "cached_input_per_token",
                        e.target.value,
                      )
                    }
                    inputProps={{ step: 0.000001 }}
                    sx={{ width: 180 }}
                  />
                  {/* No batch price fields: the gateway prices no call at
                      batch rates (its batch jobs call the provider's regular
                      API), so a batch price would change nothing. Stored
                      values are left as they are. */}
                </Stack>

                <Divider />

                {/* Capabilities */}
                <Typography variant="m3" component="h4">
                  Capabilities
                </Typography>
                <Typography variant="s3" color="text.secondary">
                  {CAPABILITIES_HELP}
                </Typography>
                <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
                  {CAPABILITY_FIELDS.map(({ key, label }) => (
                    <TextField
                      key={key}
                      select
                      size="small"
                      label={label}
                      value={capabilityState(capabilities[key])}
                      onChange={(e) =>
                        updateCapability(modelId, key, e.target.value)
                      }
                      sx={{ width: 180 }}
                    >
                      {CAPABILITY_STATES.map((st) => (
                        <MenuItem key={st.value} value={st.value}>
                          {st.label}
                        </MenuItem>
                      ))}
                    </TextField>
                  ))}
                </Stack>
              </Stack>
            </AccordionDetails>
          </Accordion>
        );
      })}
    </Box>
  );
};

export default ModelDatabaseConfigTab;
