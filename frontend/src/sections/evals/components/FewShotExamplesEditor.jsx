import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";

const filled = (value) => value != null && String(value).trim() !== "";

/**
 * Whether an entry of `config.few_shot_examples` says how to judge: its
 * verdict, expected answer or rationale. The judge reads those as text
 * (agentic_eval judged_examples.is_judged_example); a plain `{input, output}`
 * example is a sample turn, and a dataset entry names its rows.
 */
export function isStructuredFewShotExample(item) {
  if (!item || typeof item !== "object") return false;
  const judged = ["expected_output", "verdict", "rationale"].some((key) =>
    filled(item[key]),
  );
  return (
    judged || (("input" in item || "output" in item) && filled(item.label))
  );
}

/** An example that holds its own text, not a reference to a dataset. */
// eslint-disable-next-line react-refresh/only-export-components
export const isLiteralFewShotExample = (item) =>
  isStructuredFewShotExample(item) ||
  Boolean(
    item && typeof item === "object" && ("input" in item || "output" in item),
  );

/**
 * The entries without and with a judgement, each exactly as stored: a save
 * returns what it was given unless the user changes an example.
 */
export function partitionFewShotItems(items = []) {
  const list = (Array.isArray(items) ? items : []).filter(Boolean);
  return {
    datasets: list.filter((item) => !isStructuredFewShotExample(item)),
    inlineExamples: list.filter(isStructuredFewShotExample),
  };
}

// The key of an example added here and not saved yet; it never reaches a save.
const NEW_EXAMPLE_ID = /^few-shot-\d+-\d+$/;
const isNewExample = (item) =>
  isStructuredFewShotExample(item) && NEW_EXAMPLE_ID.test(item.id ?? "");
const hasText = (ex) =>
  filled(ex.input) || filled(ex.output) || filled(ex.expected_output);

/** Why an added example cannot be saved yet, or null. An empty one is left out. */
// eslint-disable-next-line react-refresh/only-export-components
export function fewShotExamplesError(items = []) {
  const { inlineExamples } = partitionFewShotItems(items);
  for (const [index, example] of inlineExamples.entries()) {
    if (isNewExample(example) && hasText(example)) {
      const [message] = Object.values(validateFewShotExample(example));
      if (message) return `Few-shot example ${index + 1}: ${message}`;
    }
  }
  return null;
}

/**
 * Validate a single structured few-shot example and return per-field messages.
 */
export function validateFewShotExample(example = {}) {
  const errors = {};
  if (!String(example.input || "").trim()) {
    errors.input = "Input is required";
  }
  if (
    !String(example.output || "").trim() &&
    !String(example.expected_output || "").trim()
  ) {
    errors.output = "Output or expected output is required";
  }
  if (example.score != null && example.score !== "") {
    const num = Number(example.score);
    if (!Number.isFinite(num) || num < 0 || num > 1) {
      errors.score = "Score must be between 0 and 1";
    }
  }
  return errors;
}

/**
 * `config.few_shot_examples` for a save: examples added here in the stored
 * shape, without the empty ones; every other entry as it is.
 */
export function serializeFewShotExamples(examples = []) {
  return (Array.isArray(examples) ? examples : [])
    .filter((ex) => ex && (!isNewExample(ex) || hasText(ex)))
    .map((ex) => {
      if (!isNewExample(ex)) return ex;
      const label =
        ex.label === "negative" || ex.verdict === "fail"
          ? "negative"
          : "positive";
      const verdict = ex.verdict || (label === "negative" ? "fail" : "pass");
      const rawScore =
        ex.score != null && ex.score !== ""
          ? Number(ex.score)
          : label === "negative"
            ? 0
            : 1;
      const clampedScore = Number.isFinite(rawScore)
        ? Math.min(1, Math.max(0, rawScore))
        : label === "negative"
          ? 0
          : 1;

      const entry = {
        input: String(ex.input || "").trim(),
        output: String(ex.output || "").trim(),
        verdict,
        score: clampedScore,
        label,
      };
      const expected = String(ex.expected_output || "").trim();
      if (expected) entry.expected_output = expected;
      const rationale = String(ex.rationale || "").trim();
      if (rationale) entry.rationale = rationale;
      return entry;
    });
}

/**
 * Merge dataset references and structured inline examples into a single
 * `few_shot_examples` array for API persistence.
 */
export function mergeFewShotPayload(datasets = [], inlineExamples = []) {
  return [
    ...(Array.isArray(datasets) ? datasets : []),
    ...serializeFewShotExamples(inlineExamples),
  ];
}

const createBlankExample = (index) => ({
  id: `few-shot-${Date.now()}-${index}`,
  input: "",
  output: "",
  expected_output: "",
  verdict: "pass",
  score: 1,
  label: "positive",
  rationale: "",
});

/**
 * Structured inline Few-Shot Examples editor for LLM/Agent judge evaluators.
 *
 * Supports positive/negative calibration chips, input/output/expected_output,
 * numeric score/verdict, and judge rationale.
 */
const FewShotExamplesEditor = ({
  examples = [],
  onChange,
  disabled = false,
  outputType = "pass_fail",
  maxExamples = 20,
}) => {
  const list = Array.isArray(examples) ? examples : [];
  const positiveCount = list.filter(
    (ex) => ex.label !== "negative" && ex.verdict !== "fail",
  ).length;
  const negativeCount = list.length - positiveCount;

  const handleAdd = () => {
    if (disabled || list.length >= maxExamples) return;
    onChange?.([...list, createBlankExample(list.length + 1)]);
  };

  const handleUpdate = (index, patch) => {
    const next = list.map((item, idx) =>
      idx === index ? { ...item, ...patch } : item,
    );
    onChange?.(next);
  };

  const handleToggleLabel = (index, nextLabel) => {
    handleUpdate(index, {
      label: nextLabel,
      verdict: nextLabel === "negative" ? "fail" : "pass",
      score: nextLabel === "negative" ? 0 : 1,
    });
  };

  const handleRemove = (index) => {
    onChange?.(list.filter((_, idx) => idx !== index));
  };

  return (
    <Box
      data-testid="few-shot-examples-editor"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
      >
        <Box>
          <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
            <Typography variant="body2" fontWeight={600}>
              Structured Few-Shot Examples
            </Typography>
            {list.length > 0 && (
              <>
                <Chip
                  size="small"
                  color="success"
                  variant="outlined"
                  label={`${positiveCount} Positive`}
                />
                <Chip
                  size="small"
                  color="error"
                  variant="outlined"
                  label={`${negativeCount} Negative`}
                />
              </>
            )}
          </Stack>
          <Typography variant="caption" color="text.secondary">
            Show the judge what passes and what fails. It reads each
            example&apos;s input, output, expected answer, verdict, score and
            rationale with its instructions.
          </Typography>
        </Box>

        <Button
          size="small"
          variant="outlined"
          disabled={disabled || list.length >= maxExamples}
          onClick={handleAdd}
          startIcon={<Iconify icon="solar:add-linear" width={13} />}
        >
          Add example
        </Button>
      </Stack>

      {list.length === 0 ? (
        <Box
          sx={{
            p: 2,
            borderRadius: 1,
            border: "1px dashed",
            borderColor: "divider",
            textAlign: "center",
          }}
        >
          <Typography variant="caption" color="text.secondary">
            No inline few-shot examples yet. Add positive and negative examples to calibrate the judge.
          </Typography>
        </Box>
      ) : (
        <Stack spacing={1.5}>
          {list.map((example, idx) => {
            const num = idx + 1;
            const isPositive =
              example.label !== "negative" && example.verdict !== "fail";
            const errors = validateFewShotExample(example);
            const showErrors = Boolean(
              example.input || example.output || example.rationale,
            );

            return (
              <Box
                key={example.id || idx}
                data-testid={`few-shot-example-${num}`}
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.neutral",
                  display: "flex",
                  flexDirection: "column",
                  gap: 1.25,
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  flexWrap="wrap"
                  gap={1}
                >
                  <Stack direction="row" alignItems="center" spacing={0.75}>
                    <Typography variant="caption" fontWeight={700}>
                      Example #{num}
                    </Typography>
                    <Chip
                      component="button"
                      type="button"
                      size="small"
                      clickable={!disabled}
                      aria-label={`Mark example ${num} positive`}
                      color={isPositive ? "success" : "default"}
                      variant={isPositive ? "filled" : "outlined"}
                      icon={<Iconify icon="solar:check-circle-bold" width={13} />}
                      label="Positive (Pass)"
                      onClick={() => !disabled && handleToggleLabel(idx, "positive")}
                    />
                    <Chip
                      component="button"
                      type="button"
                      size="small"
                      clickable={!disabled}
                      aria-label={`Mark example ${num} negative`}
                      color={!isPositive ? "error" : "default"}
                      variant={!isPositive ? "filled" : "outlined"}
                      icon={<Iconify icon="solar:danger-circle-linear" width={13} />}
                      label="Negative (Fail)"
                      onClick={() => !disabled && handleToggleLabel(idx, "negative")}
                    />
                  </Stack>

                  <Stack direction="row" alignItems="center" spacing={1}>
                    {outputType !== "pass_fail" && (
                      <TextField
                        size="small"
                        type="number"
                        label={`Example ${num} score`}
                        inputProps={{
                          min: 0,
                          max: 1,
                          step: 0.1,
                          "aria-label": `Example ${num} score`,
                        }}
                        value={example.score ?? ""}
                        disabled={disabled}
                        error={Boolean(errors.score)}
                        helperText={errors.score}
                        onChange={(e) =>
                          handleUpdate(idx, {
                            score:
                              e.target.value === ""
                                ? ""
                                : parseFloat(e.target.value),
                          })
                        }
                        sx={{ width: 110 }}
                      />
                    )}
                    <IconButton
                      size="small"
                      aria-label={`Remove example ${num}`}
                      disabled={disabled}
                      onClick={() => handleRemove(idx)}
                    >
                      <Iconify icon="solar:trash-bin-trash-bold" width={14} />
                    </IconButton>
                  </Stack>
                </Stack>

                <TextField
                  size="small"
                  fullWidth
                  multiline
                  minRows={2}
                  label={`Example ${num} input`}
                  placeholder="User prompt or model input"
                  value={example.input || ""}
                  disabled={disabled}
                  error={showErrors && Boolean(errors.input)}
                  helperText={showErrors ? errors.input : undefined}
                  onChange={(e) => handleUpdate(idx, { input: e.target.value })}
                />

                <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
                  <TextField
                    size="small"
                    fullWidth
                    multiline
                    minRows={2}
                    label={`Example ${num} output`}
                    placeholder="Candidate output being judged"
                    value={example.output || ""}
                    disabled={disabled}
                    error={showErrors && Boolean(errors.output)}
                    helperText={showErrors ? errors.output : undefined}
                    onChange={(e) =>
                      handleUpdate(idx, { output: e.target.value })
                    }
                  />
                  <TextField
                    size="small"
                    fullWidth
                    multiline
                    minRows={2}
                    label={`Example ${num} expected output`}
                    placeholder="Reference / expected answer (optional)"
                    value={example.expected_output || ""}
                    disabled={disabled}
                    onChange={(e) =>
                      handleUpdate(idx, { expected_output: e.target.value })
                    }
                  />
                </Stack>

                <TextField
                  size="small"
                  fullWidth
                  label={`Example ${num} rationale`}
                  placeholder="Explain why this example earns this verdict or score"
                  value={example.rationale || ""}
                  disabled={disabled}
                  onChange={(e) =>
                    handleUpdate(idx, { rationale: e.target.value })
                  }
                />
              </Box>
            );
          })}
        </Stack>
      )}
    </Box>
  );
};

FewShotExamplesEditor.propTypes = {
  examples: PropTypes.array,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  outputType: PropTypes.string,
  maxExamples: PropTypes.number,
};

export default FewShotExamplesEditor;
