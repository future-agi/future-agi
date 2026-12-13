import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  ButtonBase,
  Collapse,
  MenuItem,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { Bars, NoMeasurement } from "../detail/analytics/DashboardCharts";
import { COMPARE_COPY } from "../../workspace.constants";
import { compareRunName } from "./compareCells";

export const SCORE_BANDS = Array.from(
  { length: 10 },
  (_, i) => `${i * 10}–${(i + 1) * 10}%`,
);

/**
 * One row per score band, one count per run, from the runs' histograms.
 * @param {Array<{ id: string, histograms: Object }>} runs
 * @param {string} evalId
 */
export const histogramRows = (runs, evalId) =>
  SCORE_BANDS.map((label, band) => ({
    label,
    ...Object.fromEntries(
      runs.map((run) => [run.id, run.histograms?.[evalId]?.[band] ?? 0]),
    ),
  }));

// Each run's calls over ten score bands, for one evaluation, side by side in
// the runs' colours.
export default function CompareScoreChart({
  runs,
  evals,
  evalId,
  onEvalChange,
}) {
  const rows = useMemo(() => histogramRows(runs, evalId), [runs, evalId]);
  const series = runs.map((run) => ({
    key: run.id,
    label: `${run.ordinal ?? compareRunName(run)} · ${COMPARE_COPY.runLabel(run.agentLabel, run.environmentLabel)}`,
    colorIndex: run.colorIndex,
  }));
  // Open when there's something to chart, until the user toggles it.
  const [picked, setOpen] = useState(null);
  const open = picked ?? !!evalId;
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  return (
    // The top of the comparison card, above the table's bar.
    <Box
      sx={{ flexShrink: 0, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={2}
        sx={{ px: 1.5, minHeight: 44 }}
      >
        <ButtonBase
          disableRipple
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          sx={{
            flex: 1,
            justifyContent: "space-between",
            alignSelf: "stretch",
            borderRadius: 0.5,
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
            },
          }}
        >
          <Typography sx={{ typography: "s1_2", fontWeight: 500 }}>
            {COMPARE_COPY.chartTitle}
          </Typography>
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={16}
            sx={{
              color: "text.subtitle",
              transform: open ? "rotate(180deg)" : "none",
              transition: (theme) => theme.transitions.create("transform"),
              "@media (prefers-reduced-motion: reduce)": { transition: "none" },
            }}
          />
        </ButtonBase>
        {open && evals.length > 0 && (
          <TextField
            select
            size="small"
            value={evalId ?? ""}
            onChange={(e) => onEvalChange(e.target.value)}
            inputProps={{ "aria-label": COMPARE_COPY.chartEval }}
            sx={{ width: 220 }}
          >
            {evals.map((e) => (
              <MenuItem key={e.id} value={e.id}>
                {e.name}
              </MenuItem>
            ))}
          </TextField>
        )}
      </Stack>
      <Collapse in={open} timeout={reduceMotion ? 0 : "auto"} unmountOnExit>
        <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
          {evalId ? (
            <Bars
              rows={rows}
              xKey="label"
              series={series}
              stacked={false}
              legend
              height={220}
            />
          ) : (
            <NoMeasurement text={COMPARE_COPY.noScores} />
          )}
        </Box>
      </Collapse>
    </Box>
  );
}
CompareScoreChart.propTypes = {
  runs: PropTypes.array.isRequired,
  evals: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ).isRequired,
  evalId: PropTypes.string,
  onEvalChange: PropTypes.func.isRequired,
};
