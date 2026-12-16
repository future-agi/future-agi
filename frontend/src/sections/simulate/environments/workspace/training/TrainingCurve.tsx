import { Box, Chip, Skeleton, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import {
  CartesianGrid,
  ComposedChart,
  ErrorBar,
  Line,
  ResponsiveContainer,
  Scatter,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type {
  RlUiByRoundRow,
  RlUiRunHeldOutItem,
} from "src/api/simulate-environments/rlTraining";
import {
  chartTooltipProps,
  dataColor,
} from "../runs/detail/analytics/DashboardCharts";

export interface TrainingCurveProps {
  byRound: RlUiByRoundRow[];
  heldOut?: RlUiRunHeldOutItem[];
  isLoading?: boolean;
}

interface CurveDatum {
  label: string;
  passRatePct: number | null;
  attempts: number;
  scored: number;
  passed: number;
  checkpoint: string | null;
  heldOutPct: number | null;
  heldOutError: [number, number] | null;
  heldOutCi95: [number, number] | null;
}

function pct(rate: number | null | undefined): number | null {
  if (rate == null || !Number.isFinite(rate)) return null;
  return Math.round(rate * 1000) / 10;
}

export default function TrainingCurve({
  byRound,
  heldOut = [],
  isLoading = false,
}: TrainingCurveProps) {
  const theme = useTheme();
  const tick = { fontSize: 11, fill: theme.palette.text.secondary };

  if (isLoading) {
    return (
      <Box data-testid="training-curve-loading" sx={{ p: 2 }}>
        <Skeleton variant="rectangular" height={240} sx={{ borderRadius: 1 }} />
      </Box>
    );
  }

  const heldOutByCheckpoint = new Map<string, RlUiRunHeldOutItem>();
  for (const item of heldOut) {
    if (
      item.checkpoint &&
      item.pass_rate != null &&
      !item.coverage_too_low &&
      !heldOutByCheckpoint.has(item.checkpoint)
    ) {
      heldOutByCheckpoint.set(item.checkpoint, item);
    }
  }

  const rows: CurveDatum[] = byRound.map((row, idx) => {
    const label =
      row.round != null ? `R${row.round}` : row.date || `Step ${idx + 1}`;
    const ho = row.checkpoint ? heldOutByCheckpoint.get(row.checkpoint) : undefined;
    const hoPct = pct(ho?.pass_rate);
    let hoError: [number, number] | null = null;
    if (hoPct != null && ho?.ci95 && ho.ci95.length === 2) {
      const low = Math.max(0, Math.round(ho.ci95[0] * 1000) / 10);
      const high = Math.min(100, Math.round(ho.ci95[1] * 1000) / 10);
      hoError = [Math.max(0, hoPct - low), Math.max(0, high - hoPct)];
    }
    return {
      label,
      passRatePct: pct(row.pass_rate),
      attempts: row.attempts,
      scored: row.scored,
      passed: row.passed,
      checkpoint: row.checkpoint,
      heldOutPct: hoPct,
      heldOutError: hoError,
      heldOutCi95: ho?.ci95 ?? null,
    };
  });

  const hasScoredPoints = rows.some((r) => r.passRatePct != null);
  const hasHeldOutPoints = rows.some((r) => r.heldOutPct != null);
  const trainColor = dataColor(theme, 0);
  const heldOutColor = dataColor(theme, 1);

  if (!hasScoredPoints && !hasHeldOutPoints) {
    return (
      <Box
        data-testid="training-curve-empty"
        sx={{
          p: 3,
          textAlign: "center",
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Typography variant="body2" color="text.secondary">
          No scored rounds recorded yet. Pass rate appears once episodes are graded.
        </Typography>
      </Box>
    );
  }

  return (
    <Box
      data-testid="training-curve"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        p: 2,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1.5 }}
      >
        <Box>
          <Typography variant="subtitle2">Pass rate by round</Typography>
          <Typography variant="caption" color="text.secondary">
            Training pass rate per round with held-out evaluation 95% confidence intervals
          </Typography>
        </Box>
        <Stack direction="row" spacing={1}>
          <Chip
            size="small"
            variant="outlined"
            label="Training pass rate"
            sx={{ borderColor: trainColor, color: trainColor }}
          />
          {hasHeldOutPoints && (
            <Chip
              size="small"
              variant="outlined"
              label="Held-out (95% CI)"
              sx={{ borderColor: heldOutColor, color: heldOutColor }}
            />
          )}
        </Stack>
      </Stack>

      <Box sx={{ height: 260, width: "100%" }}>
        <ResponsiveContainer width="100%" height="100%">
          <ComposedChart
            data={rows}
            margin={{ top: 12, right: 20, left: 0, bottom: 4 }}
          >
            <CartesianGrid stroke={theme.palette.divider} strokeDasharray="3 4" />
            <XAxis
              dataKey="label"
              tick={tick}
              axisLine={false}
              tickLine={false}
            />
            <YAxis
              domain={[0, 100]}
              tick={tick}
              width={48}
              tickFormatter={(v) => `${v}%`}
              axisLine={false}
              tickLine={false}
            />
            <Tooltip
              {...chartTooltipProps(theme)}
              content={({ active, payload, label }) => {
                if (!active || !payload?.length) return null;
                const datum = payload[0]?.payload as CurveDatum | undefined;
                if (!datum) return null;
                return (
                  <Box
                    sx={{
                      bgcolor: "background.paper",
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                      p: 1.25,
                      boxShadow: 3,
                      fontSize: 12,
                    }}
                  >
                    <Typography variant="caption" fontWeight={600} display="block">
                      {label}
                      {datum.checkpoint ? ` · ${datum.checkpoint}` : ""}
                    </Typography>
                    <Typography variant="caption" display="block">
                      Training pass rate:{" "}
                      {datum.passRatePct != null ? `${datum.passRatePct}%` : "—"}
                    </Typography>
                    <Typography variant="caption" color="text.secondary" display="block">
                      Attempts: {datum.attempts} · Scored: {datum.scored} · Passed:{" "}
                      {datum.passed}
                    </Typography>
                    {datum.heldOutPct != null && (
                      <Typography variant="caption" display="block" sx={{ mt: 0.5 }}>
                        Held-out: {datum.heldOutPct}%
                        {datum.heldOutCi95
                          ? ` (95% CI: ${pct(datum.heldOutCi95[0])}%–${pct(datum.heldOutCi95[1])}%)`
                          : ""}
                      </Typography>
                    )}
                  </Box>
                );
              }}
            />
            <Line
              type="linear"
              dataKey="passRatePct"
              name="Training pass rate"
              stroke={trainColor}
              strokeWidth={2}
              dot={{ r: 3 }}
              isAnimationActive={false}
              connectNulls={false}
            />
            {hasHeldOutPoints && (
              <Scatter
                dataKey="heldOutPct"
                name="Held-out pass rate"
                fill={heldOutColor}
                isAnimationActive={false}
              >
                <ErrorBar
                  dataKey="heldOutError"
                  direction="y"
                  width={6}
                  strokeWidth={1.5}
                  stroke={heldOutColor}
                />
              </Scatter>
            )}
          </ComposedChart>
        </ResponsiveContainer>
      </Box>
    </Box>
  );
}
