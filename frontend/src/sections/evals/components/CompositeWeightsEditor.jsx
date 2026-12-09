import React from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Slider,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

/**
 * Effective numeric weight for a composite child row.
 * Uses explicit override in `childWeights` first, then `child.weight`, else `1`.
 */
export function effectiveChildWeight(child, childWeights = {}) {
  const raw =
    child?.seat > 1 || child?.kind === "check"
      ? child?.weight
      : childWeights?.[child?.child_id] ?? child?.weight;
  const num = Number(raw == null ? 1 : raw);
  return Number.isFinite(num) && num >= 0 ? num : 0;
}

/**
 * Compute live normalized percentages (0..100, rounded to 1 decimal place)
 * for each child evaluator in a composite.
 */
export function computeNormalizedPercentages(childrenList = [], childWeights = {}) {
  const rows = Array.isArray(childrenList) ? childrenList : [];
  const entries = rows.map((child) => ({
    key: child.child_id,
    weight: effectiveChildWeight(child, childWeights),
  }));
  const total = entries.reduce((sum, item) => sum + item.weight, 0);
  const pctMap = {};
  for (const item of entries) {
    pctMap[item.key] =
      total > 0 ? Math.round((1000 * item.weight) / total) / 10 : 0;
  }
  return pctMap;
}

/**
 * Return a preserved `child_weights` map containing ONLY explicitly specified
 * keys for current children — omitting untouched children so backend E735-4
 * preserves their persisted weights cleanly.
 */
export function buildPreservedChildWeights(childrenList = [], childWeights = {}) {
  const preserved = {};
  const map = childWeights && typeof childWeights === "object" ? childWeights : {};
  for (const child of Array.isArray(childrenList) ? childrenList : []) {
    const cid = child?.child_id;
    if (cid && Object.prototype.hasOwnProperty.call(map, cid) && map[cid] != null) {
      const val = Number(map[cid]);
      if (Number.isFinite(val) && val >= 0) {
        preserved[cid] = val;
      }
    }
  }
  return preserved;
}

/**
 * Scale every child weight proportionally so all weights sum to 1.0 (100%).
 * If all current weights are zero, distributes equal weights (`1 / n`).
 */
export function normalizeWeightsToOne(childrenList = [], childWeights = {}) {
  const rows = Array.isArray(childrenList) ? childrenList : [];
  if (rows.length === 0) return {};

  const rawWeights = rows.map((child) => ({
    id: child.child_id,
    weight: effectiveChildWeight(child, childWeights),
  }));
  const total = rawWeights.reduce((sum, item) => sum + item.weight, 0);

  const normalized = {};
  if (total <= 0) {
    const equal = Math.round((10000 / rows.length)) / 10000;
    let running = 0;
    rows.forEach((child, idx) => {
      if (idx === rows.length - 1) {
        normalized[child.child_id] = Math.round((1 - running) * 10000) / 10000;
      } else {
        normalized[child.child_id] = equal;
        running += equal;
      }
    });
    return normalized;
  }

  let running = 0;
  rawWeights.forEach((item, idx) => {
    if (idx === rawWeights.length - 1) {
      normalized[item.id] = Math.max(
        0,
        Math.round((1 - running) * 10000) / 10000,
      );
    } else {
      const scaled = Math.round((item.weight / total) * 10000) / 10000;
      normalized[item.id] = scaled;
      running += scaled;
    }
  });
  return normalized;
}

/**
 * Interactive Composite Evaluator Weights panel with per-child sliders,
 * numeric inputs, live normalized percentage display, and one-click
 * "Normalize to 100%" action — preserving omitted child weights cleanly (E735-4).
 */
const CompositeWeightsEditor = ({
  childrenList = [],
  childWeights = {},
  onChildWeightsChange,
  disabled = false,
}) => {
  const rows = Array.isArray(childrenList) ? childrenList : [];
  if (rows.length === 0) return null;

  const percentages = computeNormalizedPercentages(rows, childWeights);
  const totalWeight = rows.reduce(
    (sum, child) => sum + effectiveChildWeight(child, childWeights),
    0,
  );

  // Only update the edited child's key in childWeights so untouched/omitted
  // siblings stay omitted (E735-4 compatibility).
  const handleSingleWeightChange = (childId, rawValue) => {
    const num = parseFloat(rawValue);
    const safeWeight = Number.isFinite(num) && num >= 0 ? num : 0;
    onChildWeightsChange?.({
      ...buildPreservedChildWeights(rows, childWeights),
      [childId]: safeWeight,
    });
  };

  const handleNormalize = () => {
    onChildWeightsChange?.(normalizeWeightsToOne(rows, childWeights));
  };

  return (
    <Box
      data-testid="composite-weights-editor"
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
        <Box>
          <Typography variant="body2" fontWeight={600}>
            Composite Evaluator Weights
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Total weight: {totalWeight.toFixed(2)} · Normalized weights automatically balance scores to 100%.
          </Typography>
        </Box>

        <Button
          size="small"
          variant="outlined"
          disabled={disabled}
          onClick={handleNormalize}
        >
          Normalize to 100%
        </Button>
      </Stack>

      {totalWeight <= 0 && (
        <Alert severity="warning">
          All child weights are 0. Set at least one positive weight or click Normalize to 100%.
        </Alert>
      )}

      <Stack spacing={1}>
        {rows.map((child) => {
          const weight = effectiveChildWeight(child, childWeights);
          const pct = percentages[child.child_id] ?? 0;
          const label = child.child_name || child.child_id;
          return (
            <Stack
              key={`${child.child_id}#${child.seat ?? 1}`}
              direction={{ xs: "column", sm: "row" }}
              alignItems={{ xs: "stretch", sm: "center" }}
              spacing={1.25}
              sx={{
                p: 1,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Typography
                variant="body2"
                fontWeight={500}
                noWrap
                sx={{ minWidth: 130, flexShrink: 0 }}
              >
                {label}
              </Typography>

              <Slider
                size="small"
                min={0}
                max={Math.max(10, Math.ceil(weight))}
                step={0.1}
                value={weight}
                disabled={disabled}
                aria-label={`Weight slider for ${label}`}
                onChange={(_, val) =>
                  handleSingleWeightChange(child.child_id, val)
                }
                sx={{ flex: 1 }}
              />

              <TextField
                size="small"
                type="number"
                label={`Weight for ${label}`}
                inputProps={{ min: 0, step: 0.1 }}
                value={weight}
                disabled={disabled}
                onChange={(e) =>
                  handleSingleWeightChange(child.child_id, e.target.value)
                }
                sx={{ width: 110 }}
              />

              <Chip
                size="small"
                variant="outlined"
                color={pct > 0 ? "primary" : "default"}
                label={`${pct.toFixed(1)}%`}
                sx={{ minWidth: 64, fontVariantNumeric: "tabular-nums" }}
              />
            </Stack>
          );
        })}
      </Stack>
    </Box>
  );
};

CompositeWeightsEditor.propTypes = {
  childrenList: PropTypes.array,
  childWeights: PropTypes.object,
  onChildWeightsChange: PropTypes.func,
  disabled: PropTypes.bool,
};

export default CompositeWeightsEditor;
