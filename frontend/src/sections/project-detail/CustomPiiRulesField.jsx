import { Box, Button, IconButton, TextField, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useState } from "react";
import { Controller, useFieldArray, useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import { useDebounce } from "src/hooks/use-debounce";

import {
  CUSTOM_PII_PREVIEW_DEBOUNCE_MS,
  MAX_CUSTOM_PII_PATTERN_LENGTH,
  MAX_CUSTOM_PII_PREVIEW_LENGTH,
  MAX_CUSTOM_PII_RULES,
} from "./customPiiRules";
import { useCustomPiiPreview } from "./useCustomPiiPreview";

const RULE_FIELDS = [
  { key: "name", label: "Name", aria: "name", flex: 1, maxLength: 64 },
  {
    key: "regex",
    label: "Pattern (RE2)",
    aria: "pattern",
    flex: 2,
    maxLength: MAX_CUSTOM_PII_PATTERN_LENGTH,
  },
  {
    key: "replacement",
    label: "Replace with",
    aria: "replacement",
    flex: 1,
    maxLength: 64,
  },
];

// ``disabled`` is set for a user who cannot edit the project: the rules show,
// but none can be added, changed or removed. The sample preview stays usable.
const CustomPiiRulesField = ({ control, errors, disabled = false }) => {
  const { fields, append, remove } = useFieldArray({
    control,
    name: "piiCustomRules",
  });
  const rules = useWatch({ control, name: "piiCustomRules" }) ?? [];
  const [sample, setSample] = useState("");
  // Evaluate only after typing pauses; rules are compared by value because
  // useWatch may return a new array on every render.
  const debounced = useDebounce(
    JSON.stringify([sample, rules]),
    CUSTOM_PII_PREVIEW_DEBOUNCE_MS,
  );
  // Evaluated in a Web Worker that is terminated when it takes too long.
  const preview = useCustomPiiPreview(debounced);
  const atLimit = fields.length >= MAX_CUSTOM_PII_RULES;

  return (
    <Box
      role="group"
      aria-label="Custom masking rules"
      sx={{ width: "100%", display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography typography="s2" fontWeight="fontWeightMedium">
        Custom masking rules
      </Typography>
      <Typography typography="s2_1" color="text.secondary">
        Applied in order after built-in PII detection. Patterns use RE2 syntax
        (no lookarounds, backreferences or (?i); use [Aa] for case); every match
        is replaced with the given text. Up to {MAX_CUSTOM_PII_RULES} rules.
      </Typography>
      {fields.map((item, index) => (
        <Box
          key={item.id}
          sx={{ display: "flex", gap: 1, alignItems: "flex-start" }}
        >
          {RULE_FIELDS.map(({ key, label, aria, flex, maxLength }) => (
            <Controller
              key={key}
              name={`piiCustomRules.${index}.${key}`}
              control={control}
              render={({ field: { ref, ...field } }) => (
                <TextField
                  {...field}
                  value={field.value ?? ""}
                  inputRef={ref}
                  size="small"
                  label={label}
                  disabled={disabled}
                  sx={{ flex }}
                  inputProps={{
                    "aria-label": `Rule ${index + 1} ${aria}`,
                    maxLength,
                  }}
                  error={!!errors?.piiCustomRules?.[index]?.[key]}
                  helperText={errors?.piiCustomRules?.[index]?.[key]?.message}
                />
              )}
            />
          ))}
          <IconButton
            size="small"
            aria-label={`Remove rule ${index + 1}`}
            disabled={disabled}
            onClick={() => remove(index)}
            sx={{ mt: 0.5 }}
          >
            <Iconify icon="solar:trash-bin-trash-linear" />
          </IconButton>
        </Box>
      ))}
      <Box>
        <Button
          size="small"
          variant="outlined"
          disabled={disabled || atLimit}
          onClick={() => append({ name: "", regex: "", replacement: "" })}
        >
          Add rule
        </Button>
      </Box>
      {fields.length > 0 && (
        <>
          <TextField
            size="small"
            fullWidth
            multiline
            minRows={2}
            label="Sample text"
            inputProps={{
              "aria-label": "Sample text",
              maxLength: MAX_CUSTOM_PII_PREVIEW_LENGTH,
            }}
            value={sample}
            onChange={(event) => setSample(event.target.value)}
          />
          <Typography typography="s2_1" color="text.secondary">
            Preview
          </Typography>
          <Box
            data-testid="custom-pii-preview"
            sx={{
              p: 1,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "4px",
              fontFamily: "monospace",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              minHeight: 32,
            }}
          >
            {preview.text}
          </Box>
          {preview.invalid.length > 0 && (
            <Typography typography="s2_1" color="error.main">
              The preview cannot evaluate: {preview.invalid.join(", ")}. The
              server checks every pattern when you save.
            </Typography>
          )}
        </>
      )}
    </Box>
  );
};

CustomPiiRulesField.propTypes = {
  control: PropTypes.object.isRequired,
  errors: PropTypes.object,
  disabled: PropTypes.bool,
};

export default CustomPiiRulesField;
