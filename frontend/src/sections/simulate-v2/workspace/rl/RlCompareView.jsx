import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  IconButton,
  MenuItem,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import { SegmentedTabs } from "src/components/tabs/tabs";
import {
  SAME_WITHIN_PTS,
  comparableRunsOf,
  compareRuns,
} from "../../_mock/rlRuns";
import { FoldableChartCard, PassRateChart } from "./RlParts";
import {
  NUM_SX,
  TABLE_SX,
  dateTimeText,
  deltaColor,
  pctText,
  ptsText,
} from "./rlFormat";

const SHOW = [
  { id: "all", label: "All" },
  { id: "worse", label: "Worse" },
  { id: "better", label: "Better" },
];

/* One run picker: the run's name and when it started. */
function RunPicker({ label, value, options, onChange }) {
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
        {label}
      </Typography>
      <TextField
        select
        size="small"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        inputProps={{ "aria-label": label }}
        sx={{
          minWidth: 220,
          "& .MuiInputBase-root": { height: 32, typography: "s2" },
        }}
      >
        {options.map((r) => (
          <MenuItem key={r.id} value={r.id} sx={{ typography: "s2" }}>
            {r.name}
            <Box
              component="span"
              sx={{ color: "text.tertiary", ml: 1, typography: "s3" }}
            >
              {dateTimeText(r.startedAt)}
            </Box>
          </MenuItem>
        ))}
      </TextField>
    </Stack>
  );
}
RunPicker.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  options: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
};

/*
  Two training runs of the same way in, always read earlier → later, whatever
  order they were picked in: the overall change and how many scenarios got
  better or worse first, then the curves, then each scenario, worst first.
*/
export default function RlCompareView({ a, b, runs, onBack, onPick }) {
  const [show, setShow] = useState("all");
  const cmp = useMemo(() => compareRuns(a, b), [a, b]);
  const { from, to } = cmp;
  /* Any run of the same way in can sit on either side. */
  const options = [a, ...comparableRunsOf(runs, a)].sort(
    (x, y) => Date.parse(y.startedAt) - Date.parse(x.startedAt),
  );
  const pick = (side, id) => {
    const other = side === "from" ? to.id : from.id;
    if (id === other) return;
    onPick(id, other);
  };
  const rows =
    show === "all" ? cmp.rows : cmp.rows.filter((r) => r.change === show);
  const trend = (d) => (d > 0 ? "better" : d < 0 ? "worse" : "flat");

  return (
    <Stack spacing={2}>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {/* Back to the training runs, like every page's back arrow. */}
        <IconButton
          size="small"
          onClick={onBack}
          aria-label="Back to training runs"
          sx={{ flexShrink: 0 }}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={20} />
        </IconButton>
        <Typography sx={{ typography: "m3", fontWeight: 600, flex: 1 }}>
          Compare training runs
        </Typography>
        <RunPicker
          label="From"
          value={from.id}
          options={options}
          onChange={(id) => pick("from", id)}
        />
        <Iconify
          icon="solar:arrow-right-linear"
          width={16}
          sx={{ color: "text.tertiary" }}
        />
        <RunPicker
          label="To"
          value={to.id}
          options={options}
          onChange={(id) => pick("to", id)}
        />
      </Stack>

      <MetricStrip
        items={[
          {
            key: "rate",
            label: "Pass rate",
            value: `${pctText(from.passRate)} → ${pctText(to.passRate)}`,
            change: ptsText(cmp.delta) || null,
            trend: trend(cmp.delta),
            hint: `${from.name} → ${to.name}`,
          },
          {
            key: "worse",
            label: "Worse",
            value: String(cmp.worse),
            hint: "scenarios",
            tooltip: `Down ${SAME_WITHIN_PTS} pts or more · click to show`,
            onClick: () => setShow("worse"),
          },
          {
            key: "better",
            label: "Better",
            value: String(cmp.better),
            hint: "scenarios",
            tooltip: `Up ${SAME_WITHIN_PTS} pts or more · click to show`,
            onClick: () => setShow("better"),
          },
          {
            key: "same",
            label: "About the same",
            value: String(cmp.same),
            hint: `within ${SAME_WITHIN_PTS} pts`,
          },
        ]}
      />

      <FoldableChartCard title="Pass rate over time">
        <Box sx={{ p: 1.5 }}>
          <PassRateChart
            lines={[
              { name: to.name, series: to.series },
              { name: from.name, series: from.series, dashed: true },
            ]}
            rounds={
              Math.max(
                to.rounds?.at(-1)?.round || 0,
                from.rounds?.at(-1)?.round || 0,
              ) || undefined
            }
          />
        </Box>
      </FoldableChartCard>

      <Box>
        <Stack direction="row" alignItems="center" sx={{ mb: 1 }}>
          <Typography sx={{ typography: "s1", fontWeight: 600, flex: 1 }}>
            Scenarios
            <Box
              component="span"
              sx={{ typography: "s2", fontWeight: 400, color: "text.tertiary" }}
            >
              {" · worst change first"}
            </Box>
          </Typography>
          <SegmentedTabs value={show} onChange={(_, v) => setShow(v)}>
            {SHOW.map((s) => (
              <Tab
                key={s.id}
                value={s.id}
                label={
                  s.id === "all"
                    ? `All ${cmp.rows.length}`
                    : `${s.label} ${cmp[s.id]}`
                }
              />
            ))}
          </SegmentedTabs>
        </Stack>
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" sx={TABLE_SX}>
            <TableHead>
              <TableRow>
                <TableCell>Scenario</TableCell>
                <TableCell sx={{ textAlign: "right" }}>{from.name}</TableCell>
                <TableCell sx={{ textAlign: "right" }}>{to.name}</TableCell>
                <TableCell sx={{ textAlign: "right" }}>Change</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={r.id}>
                  <TableCell sx={{ maxWidth: 420 }}>
                    <Typography noWrap sx={{ typography: "s2" }}>
                      {r.title}
                      {r.variant && (
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {` · ${r.variant}`}
                        </Box>
                      )}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                    <Tooltip
                      arrow
                      title={
                        r.before ? `${r.before.passed}/${r.before.scored}` : ""
                      }
                    >
                      <span>{pctText(r.was)}</span>
                    </Tooltip>
                  </TableCell>
                  <TableCell sx={{ ...NUM_SX, color: "text.primary" }}>
                    <Tooltip arrow title={`${r.passed}/${r.scored}`}>
                      <span>{pctText(r.rate)}</span>
                    </Tooltip>
                  </TableCell>
                  <TableCell
                    sx={{
                      ...NUM_SX,
                      color:
                        r.change === "same"
                          ? "text.tertiary"
                          : deltaColor(r.delta),
                      fontWeight:
                        r.change === "better" || r.change === "worse"
                          ? 600
                          : 400,
                    }}
                  >
                    {ptsText(r.delta) || "—"}
                  </TableCell>
                </TableRow>
              ))}
              {!rows.length && (
                <TableRow>
                  <TableCell
                    colSpan={4}
                    sx={{ typography: "s3", color: "text.tertiary" }}
                  >
                    {show === "worse"
                      ? "No scenario got worse."
                      : "No scenario got better."}
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </Box>
      </Box>
    </Stack>
  );
}
RlCompareView.propTypes = {
  a: PropTypes.object.isRequired,
  b: PropTypes.object.isRequired,
  runs: PropTypes.array.isRequired,
  onBack: PropTypes.func.isRequired,
  /* Shows another pair: (one run id, the other). */
  onPick: PropTypes.func.isRequired,
};
