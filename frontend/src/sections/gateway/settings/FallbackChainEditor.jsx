/* eslint-disable react/prop-types */
import Section from "src/components/section";
import React from "react";
import { Stack, MenuItem, Typography } from "@mui/material";
import {
  AdminButton as Button,
  AdminIconButton as IconButton,
  AdminTextField as TextField,
} from "../components/GatewayWriteControls";
import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { Glyph } from "./ui";
import { fieldRowSx } from "../components/frame/fieldRow";
import FallbackChainWarning from "../fallbacks/FallbackChainWarning";
import {
  MAX_MODEL_FALLBACKS,
  FALLBACK_LIMIT_MESSAGE,
} from "../fallbacks/fallbackLimits";
import { fallbackField, useOfferedModels, useTyped } from "./typedEntries";

const FallbackChainEditor = ({
  primaryModel,
  fallbacks,
  onChange,
  onRemoveChain = undefined,
  models: modelsProp = undefined,
  usedPrimaries = [],
  // What is chosen and not added yet (typedEntries.js), kept by the editor.
  typed: editorTyped = undefined,
  onTypedChange = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const [typed, type] = useTyped(editorTyped, onTypedChange);
  const field = fallbackField(primaryModel);
  const newFallback = typed[field] ?? "";
  const dynamicModels = useAvailableModels();
  const models = modelsProp || dynamicModels;
  const offered = useOfferedModels(models, newFallback, () =>
    type({ [field]: "" }),
  );
  const primaryChoices = Array.from(new Set([primaryModel, ...models]));
  const handlePrimaryChange = (e) => {
    const next = e.target.value;
    if (!next.trim() || (next !== primaryModel && usedPrimaries.includes(next)))
      return;
    onChange(next, fallbacks);
    type({ [field]: "", [fallbackField(next)]: newFallback });
  };

  const handleFallbackChange = (index, value) => {
    if (!value.trim()) return;
    const updated = [...fallbacks];
    updated[index] = value;
    onChange(primaryModel, updated);
  };

  const atLimit = fallbacks.length >= MAX_MODEL_FALLBACKS;
  const handleAddFallback = () => {
    if (atLimit || !newFallback.trim() || !models.includes(newFallback)) return;
    onChange(primaryModel, [...fallbacks, newFallback]);
    type({ [field]: "" });
  };

  const handleRemoveFallback = (index) => {
    const updated = fallbacks.filter((_, i) => i !== index);
    onChange(primaryModel, updated);
  };

  return (
    <Section variant="panel" sx={{ mb: 1 }}>
      {confirmation}

      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        flexWrap="wrap"
        sx={fieldRowSx}
      >
        <TextField
          select
          size="small"
          value={primaryModel}
          onChange={handlePrimaryChange}
          sx={{ minWidth: 160 }}
          label="Primary"
        >
          {primaryChoices.map((m) => (
            <MenuItem
              key={m}
              value={m}
              disabled={m !== primaryModel && usedPrimaries.includes(m)}
            >
              {m}
              {m !== primaryModel && usedPrimaries.includes(m)
                ? " (already has a chain)"
                : ""}
            </MenuItem>
          ))}
        </TextField>

        {fallbacks.map((fb, i) => (
          <React.Fragment key={i}>
            <Glyph name="arrow" sx={{ color: "text.secondary" }} />
            <TextField
              select
              size="small"
              value={fb}
              onChange={(e) => handleFallbackChange(i, e.target.value)}
              sx={{ minWidth: 160 }}
              label={`Fallback ${i + 1}`}
            >
              {Array.from(new Set([fb, ...models])).map((m) => (
                <MenuItem key={m} value={m}>
                  {m}
                </MenuItem>
              ))}
            </TextField>
            <IconButton
              size="small"
              aria-label={`Remove fallback ${i + 1}`}
              onClick={() =>
                requestRemoval(`Fallback ${fb} from ${primaryModel}`, () =>
                  handleRemoveFallback(i),
                )
              }
            >
              <Glyph name="close" />
            </IconButton>
          </React.Fragment>
        ))}

        <TextField
          select
          size="small"
          label="New fallback"
          inputProps={{ "aria-label": `New fallback for ${primaryModel}` }}
          // The visible label stays "New fallback"; the select is named for
          // its primary, so each chain's add-select says which chain it adds
          // to (a label id would name it "New fallback" only).
          SelectProps={{ labelId: undefined }}
          value={offered.includes(newFallback) ? newFallback : ""}
          onChange={(e) => type({ [field]: e.target.value })}
          disabled={atLimit || models.length === 0}
          sx={{ minWidth: 160 }}
        >
          <MenuItem value="">None</MenuItem>
          {offered.map((model) => (
            <MenuItem key={model} value={model}>
              {model}
            </MenuItem>
          ))}
        </TextField>
        <Button
          variant="outlined"
          size="small"
          onClick={handleAddFallback}
          disabled={
            atLimit || !newFallback.trim() || !models.includes(newFallback)
          }
          startIcon={<Glyph name="add" />}
        >
          Add fallback
        </Button>

        {onRemoveChain && (
          <IconButton
            size="small"
            aria-label={`Remove fallback chain ${primaryModel}`}
            onClick={() =>
              requestRemoval(`Fallback chain ${primaryModel}`, onRemoveChain)
            }
            sx={{ ml: "auto" }}
          >
            <Glyph name="delete" sx={{ color: "text.secondary" }} />
          </IconButton>
        )}
      </Stack>
      <FallbackChainWarning
        fallbacks={fallbacks}
        onTrim={() =>
          onChange(primaryModel, fallbacks.slice(0, MAX_MODEL_FALLBACKS))
        }
      />
      {atLimit && (
        <Typography variant="caption" color="text.secondary" role="status">
          {FALLBACK_LIMIT_MESSAGE}
        </Typography>
      )}
    </Section>
  );
};

export default FallbackChainEditor;
