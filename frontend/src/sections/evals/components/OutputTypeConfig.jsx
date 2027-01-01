import {
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  IconButton,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  Slider,
  TextField,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import RequiredMark from "src/components/RequiredMark";
import {
  DUPLICATE_CHOICE,
  ONE_SCORED_CHOICE,
  TOO_FEW_CHOICES,
  applyChoiceDrafts,
  choiceError,
  duplicateChoices,
} from "../utils/choiceLabels";

const OutputTypeConfig = ({
  outputType,
  onOutputTypeChange,
  choiceScores,
  onChoiceScoresChange,
  passThreshold,
  onPassThresholdChange,
  multiChoice = false,
  onMultiChoiceChange,
  disabled = false,
  // When true, the pass_fail / scoring / deterministic category radio is
  // locked, but everything inside the chosen category (choice labels,
  // scores, pass threshold) remains editable. Used to prevent users from
  // switching the fundamental output shape while still letting them tune it.
  categoryLocked = false,
  // L7c g7 (evalcreate:output-type): Create offers no Choices output: a
  // choice label never reaches a judged cell, so the option is absent there
  // (an eval that already is Choices still shows it).
  hideChoices = false,
  isJevModel = false,
  modelLabel = "Jev",
  // Told why the choices on screen cannot be saved ("" when they can),
  // including names typed but not accepted, so the form can hold its Save.
  onChoiceErrorChange,
  // Told while a new choice name is being typed. The rename itself reaches
  // onChoiceScoresChange when the field loses focus, but a form that enables
  // Save on an unsaved change has to know before that click.
  onChoiceDraftChange,
}) => {
  // Category radio is locked if either the whole component is disabled OR
  // categoryLocked is explicitly set.
  const radioDisabled = disabled || categoryLocked;
  // Names typed but not accepted, by the choice's saved label.
  const [drafts, setDrafts] = useState({});
  const duplicates = useMemo(
    () => duplicateChoices(choiceScores, drafts),
    [choiceScores, drafts],
  );
  const choicesError = disabled
    ? ""
    : choiceError(outputType, choiceScores, drafts);
  useEffect(() => {
    onChoiceErrorChange?.(choicesError);
  }, [choicesError, onChoiceErrorChange]);
  useEffect(() => () => onChoiceErrorChange?.(""), [onChoiceErrorChange]);

  // Direction of the score scale for the Scoring output type. Default: higher
  // score is better (1 = good/green, 0 = bad/red). For negative-meaning evals
  // (e.g. toxicity, hallucination) the user flips this so a lower score is the
  // good outcome and the badge roles invert. Creation-time hint only.
  const [lowerIsBetter, setLowerIsBetter] = useState(false);

  const scoreBadgeRole = useCallback(
    (score) => {
      const isGood = lowerIsBetter ? score <= 0.3 : score >= 0.7;
      const isMid = lowerIsBetter ? score <= 0.7 : score >= 0.3;
      return isGood ? "success" : isMid ? "warning" : "danger";
    },
    [lowerIsBetter],
  );

  // Add an empty row — user types the label inline
  const handleAddEmptyRow = useCallback(
    (defaultScore = 0.5) => {
      const existing = choiceScores || {};
      const existingLower = new Set(
        Object.keys(existing).flatMap((k) => [
          k.toLowerCase(),
          String(drafts[k] ?? k)
            .trim()
            .toLowerCase(),
        ]),
      );
      let idx = Object.keys(existing).length + 1;
      while (existingLower.has(`choice ${idx}`)) {
        idx += 1;
      }
      const key = `Choice ${idx}`;
      onChoiceScoresChange({ ...existing, [key]: defaultScore });
    },
    [choiceScores, drafts, onChoiceScoresChange],
  );

  // Accept every typed name that is now free. Called when a name field loses
  // focus and when a row goes, so a name that repeated another is taken as
  // soon as the other row changes.
  const acceptDrafts = useCallback(
    (scores, typed) => {
      const next = applyChoiceDrafts(scores, typed);
      setDrafts(next.drafts);
      if (
        Object.keys(next.scores).join("\n") !==
        Object.keys(choiceScores || {}).join("\n")
      )
        onChoiceScoresChange(next.scores);
    },
    [choiceScores, onChoiceScoresChange],
  );

  const handleRemoveChoice = useCallback(
    (key) => {
      const { [key]: _removed, ...rest } = choiceScores || {};
      const { [key]: _typed, ...typed } = drafts;
      acceptDrafts(rest, typed);
    },
    [choiceScores, drafts, acceptDrafts],
  );

  // One choice's name field: keep defaultValue={label} so the DOM value
  // attribute stays anchored to the committed label until blur (matching
  // existing E2E locators), while `drafts` tracks typed text live so repeated
  // names stay on screen with an error and hold Save.
  const nameField = (label) => ({
    defaultValue: drafts[label] ?? label,
    onChange: (e) => {
      const typed = e.target.value;
      setDrafts((prev) => ({ ...prev, [label]: typed }));
      // A blank name, or the same one with spaces, renames nothing on blur.
      const name = typed.trim();
      if (name && name !== label) onChoiceDraftChange?.();
    },
    onBlur: (e) => {
      if (drafts[label] === undefined) return;
      if (!drafts[label].trim()) {
        e.target.value = label;
      }
      acceptDrafts(choiceScores, drafts);
    },
    error: duplicates.has(label),
    helperText: duplicates.has(label) ? DUPLICATE_CHOICE : undefined,
  });

  const handleScoreChange = useCallback(
    (key, value) => {
      const num = parseFloat(value);
      if (!isNaN(num) && num >= 0 && num <= 1) {
        onChoiceScoresChange({ ...choiceScores, [key]: num });
      }
    },
    [choiceScores, onChoiceScoresChange],
  );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      {/* Output Type Selection */}
      <Box>
        <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
          Output Type
          <RequiredMark />
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ mb: 1, display: "block" }}
        >
          Select your preferred evaluation output format.
        </Typography>
        {radioDisabled && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.75,
              mb: 1,
            }}
          >
            <Iconify
              icon="solar:info-circle-bold"
              width={13}
              height={13}
              sx={{ color: "text.disabled", flexShrink: 0 }}
            />
            <Typography variant="caption" color="text.secondary">
              Output type is fixed for this evaluation and can&apos;t be
              changed.
            </Typography>
          </Box>
        )}
        <CustomTooltip
          size="small"
          type="black"
          show={radioDisabled}
          title="Output type is fixed for this evaluation and can't be changed."
          arrow
          placement="top"
        >
          <Box
            component="span"
            sx={{
              display: "inline-block",
              cursor: radioDisabled ? "not-allowed" : "default",
            }}
          >
            <RadioGroup
              row
              value={outputType}
              onChange={(e) => {
                const val = e.target.value;
                onOutputTypeChange(val);
                const hasChoices = Object.keys(choiceScores || {}).length > 0;
                if (val === "deterministic" && !hideChoices && !hasChoices) {
                  onChoiceScoresChange({ "Choice 1": 0.5 });
                }
                // Scoring starts with no choices. Any choice map makes the
                // judge pick one of its labels instead of returning a number,
                // so only choices added in Scoring itself are kept.
                if (val === "percentage" && hasChoices) {
                  setDrafts({});
                  onChoiceScoresChange({});
                }
              }}
              sx={{
                px: 0.25,
                ...(radioDisabled && { pointerEvents: "none" }),
              }}
            >
              <FormControlLabel
                value="pass_fail"
                control={<Radio size="small" disabled={radioDisabled} />}
                label="Pass/fail"
              />
              <FormControlLabel
                value="percentage"
                control={<Radio size="small" disabled={radioDisabled} />}
                label="Scoring"
              />
              {hideChoices && outputType !== "deterministic" ? null : (
                <FormControlLabel
                  value="deterministic"
                  control={<Radio size="small" disabled={radioDisabled} />}
                  label="Choices"
                />
              )}
            </RadioGroup>
          </Box>
        </CustomTooltip>
      </Box>

      {/* ══════ Scoring mode ══════ */}
      {outputType === "percentage" && (
        <>
          {/* Score mapping */}
          {!hideChoices && (!isJevModel || Object.keys(choiceScores || {}).length > 0) && (
            <Box>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ mb: 1, display: "block" }}
              >
                Leave this empty to get a score from 0 to 1. To have the
                evaluator pick a category instead, add at least two choices.
                Each choice maps to a score between 0 and 1. All choices and
                scores must be unique.
              </Typography>

              {/* Score direction — flips the colour scale for negative metrics */}
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={lowerIsBetter}
                    onChange={(e) => setLowerIsBetter(e.target.checked)}
                    disabled={disabled}
                    sx={{ mt: -0.25 }}
                  />
                }
                label={
                  <Typography variant="caption" color="text.secondary">
                    On for metrics where a low score is good (e.g. toxicity) —
                    flips the colours so 0 is green and 1 is red.
                  </Typography>
                }
                sx={{ alignItems: "flex-start", mb: 1.5, mx: 0 }}
              />

              {Object.entries(choiceScores || {}).map(([label, score], row) => (
                <Box
                  key={row}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1.5,
                    py: 0.75,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <TextField
                    key={label}
                    size="small"
                    {...nameField(label)}
                    disabled={disabled}
                    placeholder="Choice name"
                    sx={{
                      flex: 1,
                      "& .MuiInputBase-root": { fontSize: "11px", height: 30 },
                    }}
                  />
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    sx={{ whiteSpace: "nowrap" }}
                  >
                    Will be shown as
                  </Typography>
                  <Slider
                    size="small"
                    value={score}
                    onChange={(_, val) => handleScoreChange(label, val)}
                    min={0}
                    max={1}
                    step={0.1}
                    disabled={disabled}
                    valueLabelDisplay="auto"
                    valueLabelFormat={(v) => v.toFixed(1)}
                    sx={{ width: 80 }}
                  />
                  {/* Same bands as before the design system: 0.7 and up passes, below 0.3 fails. */}
                  <StatusBadge
                    role={scoreBadgeRole(score)}
                    label={score.toFixed(1)}
                    variant="badge"
                    dot={false}
                    size="sm"
                  />
                  <IconButton
                    size="small"
                    onClick={() => handleRemoveChoice(label)}
                    disabled={disabled}
                  >
                    <Iconify icon="solar:trash-bin-trash-bold" width={14} />
                  </IconButton>
                </Box>
              ))}

              {/* Add Choice button */}
              <Button
                size="small"
                color="primary"
                startIcon={<Iconify icon="solar:add-linear" width={13} />}
                onClick={() => handleAddEmptyRow(0.5)}
                disabled={disabled}
                sx={{
                  mt: 1,
                  alignSelf: "flex-start",
                }}
              >
                Add Choice
              </Button>
              {choicesError === ONE_SCORED_CHOICE && (
                <Typography
                  variant="caption"
                  color="error.main"
                  role="alert"
                  sx={{ display: "block" }}
                >
                  {choicesError}
                </Typography>
              )}
            </Box>
          )}
        </>
      )}

      {(outputType === "percentage" ||
        (isJevModel && outputType === "pass_fail")) && (
        <>
          {/* Pass Threshold */}
          <Box>
            <Typography variant="body2" fontWeight={600} sx={{ mb: 0.5 }}>
              Pass threshold
              <Box component="span" sx={{ ml: 1, color: "text.secondary" }}>
                {Math.round(passThreshold * 100)}%
              </Box>
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ mb: 1, display: "block" }}
            >
              Set the minimum score required for an item to pass. Accepts values
              between 0% and 100%.
            </Typography>
            <Box sx={{ display: "flex", alignItems: "center", gap: 2, px: 1 }}>
              <Typography variant="caption">0</Typography>
              <Slider
                aria-label="Pass threshold"
                disabled={isJevModel && disabled}
                value={Math.round(passThreshold * 100)}
                onChange={(_, val) => onPassThresholdChange(val / 100)}
                min={0}
                max={100}
                size="small"
                valueLabelDisplay="auto"
                valueLabelFormat={(v) => `${Math.round(v)}%`}
              />
              <Typography variant="caption">100%</Typography>
            </Box>
          </Box>
        </>
      )}

      {/* ══════ Choices mode — label + pass/fail/neutral ══════ */}
      {outputType === "deterministic" && (
        <Box>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ mb: 1, display: "block" }}
          >
            Create a list of predefined categories. Used when multi_choice is
            true. The output score will be in the range of 0-1
          </Typography>

          {/* Choice rows — label + pass/fail/neutral selector */}
          {Object.entries(choiceScores || {}).map(([label, category], row) => {
            const catValue =
              typeof category === "number"
                ? category >= 0.7
                  ? "pass"
                  : category <= 0.3
                    ? "fail"
                    : "neutral"
                : category || "neutral";
            return (
              <Box
                key={row}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1.5,
                  py: 0.75,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <TextField
                  key={label}
                  size="small"
                  {...nameField(label)}
                  disabled={disabled}
                  placeholder="Choice name"
                  sx={{
                    flex: 1,
                    "& .MuiInputBase-root": { fontSize: "11px", height: 30 },
                  }}
                />
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ whiteSpace: "nowrap" }}
                >
                  Will be shown as
                </Typography>
                <Select
                  size="small"
                  value={catValue}
                  disabled={disabled}
                  onChange={(e) => {
                    const map = { pass: 1, neutral: 0.5, fail: 0 };
                    onChoiceScoresChange({
                      ...choiceScores,
                      [label]: map[e.target.value] ?? 0.5,
                    });
                  }}
                  sx={{ minWidth: 120, fontSize: "11px", height: 30 }}
                  renderValue={(val) => (
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                      <Box
                        sx={{
                          width: 10,
                          height: 10,
                          borderRadius: "4px",
                          backgroundColor:
                            val === "pass"
                              ? "status.success.solid"
                              : val === "fail"
                                ? "status.danger.solid"
                                : "primary.light",
                        }}
                      />
                      <span>
                        {val === "pass"
                          ? "Pass"
                          : val === "fail"
                            ? "Fail"
                            : "Neutral"}
                      </span>
                    </Box>
                  )}
                >
                  <MenuItem value="pass" sx={{ gap: 1 }}>
                    <Box
                      sx={{
                        width: 10,
                        height: 10,
                        borderRadius: "4px",
                        backgroundColor: "status.success.solid",
                      }}
                    />
                    Pass
                  </MenuItem>
                  <MenuItem value="neutral" sx={{ gap: 1 }}>
                    <Box
                      sx={{
                        width: 10,
                        height: 10,
                        borderRadius: "4px",
                        backgroundColor: "primary.light",
                      }}
                    />
                    Neutral
                  </MenuItem>
                  <MenuItem value="fail" sx={{ gap: 1 }}>
                    <Box
                      sx={{
                        width: 10,
                        height: 10,
                        borderRadius: "4px",
                        backgroundColor: "status.danger.solid",
                      }}
                    />
                    Fail
                  </MenuItem>
                </Select>
                <IconButton
                  size="small"
                  onClick={() => handleRemoveChoice(label)}
                  disabled={disabled}
                >
                  <Iconify icon="solar:trash-bin-trash-bold" width={14} />
                </IconButton>
              </Box>
            );
          })}

          {/* Add Choice button */}
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "flex-start",
              mt: 1,
            }}
          >
            <Button
              size="small"
              color="primary"
              startIcon={<Iconify icon="solar:add-linear" width={13} />}
              onClick={() => handleAddEmptyRow(0.5)}
              disabled={disabled}
            >
              Add Choice
            </Button>
            {choicesError === TOO_FEW_CHOICES && (
              <Typography variant="caption" color="error.main" role="alert">
                {choicesError}
              </Typography>
            )}

            {/* Multi-choice checkbox */}
            <FormControlLabel
              control={
                <Checkbox
                  size="small"
                  checked={multiChoice}
                  onChange={(e) => onMultiChoiceChange?.(e.target.checked)}
                  disabled={disabled || isJevModel}
                />
              }
              label={
                <Typography variant="caption" color="text.secondary">
                  Allow multiple choices (LLM can select more than one)
                </Typography>
              }
              sx={{ mt: 0.5, px: 0.25 }}
            />
            {isJevModel && (
              <Typography variant="caption" color="text.secondary">
                {modelLabel} selects one choice only. Your multi-choice setting
                is preserved.
              </Typography>
            )}
          </Box>
        </Box>
      )}
    </Box>
  );
};

OutputTypeConfig.propTypes = {
  outputType: PropTypes.oneOf(["pass_fail", "percentage", "deterministic"]),
  hideChoices: PropTypes.bool,
  onOutputTypeChange: PropTypes.func.isRequired,
  choiceScores: PropTypes.object,
  onChoiceScoresChange: PropTypes.func.isRequired,
  passThreshold: PropTypes.number,
  onPassThresholdChange: PropTypes.func.isRequired,
  multiChoice: PropTypes.bool,
  onMultiChoiceChange: PropTypes.func,
  disabled: PropTypes.bool,
  categoryLocked: PropTypes.bool,
  isJevModel: PropTypes.bool,
  modelLabel: PropTypes.string,
  onChoiceErrorChange: PropTypes.func,
  onChoiceDraftChange: PropTypes.func,
};

export default OutputTypeConfig;
