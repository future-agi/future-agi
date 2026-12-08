import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  InputAdornment,
  Menu,
  MenuItem,
  Stack,
  Tab,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import CompareLetter from "../../run/CompareLetter";
import {
  RL_WAYS,
  SAME_WITHIN_PTS,
  compareRuns,
  deltaPts,
  variantOfScenarioId,
} from "../../_mock/rlRuns";
import { FoldableChartCard, PassRateChart } from "./RlParts";
import { dateTimeText, deltaColor, pctText, ptsText } from "./rlFormat";

const SHOW = [
  { id: "all", label: "All" },
  { id: "worse", label: "Worse" },
  { id: "better", label: "Better" },
];
const rateOf = (s) => (s && s.scored ? s.passed / s.scored : null);
const arrow = (d) => (d > 0 ? "▲" : "▼");

/*
  Training runs side by side, laid out like simulation runs' Compare (user,
  8 Dec): Back, then a chip per run (its badge, name and pass rate; the
  earliest is the baseline) with Add run, then the verdict line, the curves,
  and one row per scenario with a column per run, worst change first. Every
  number is read against the baseline. Only runs of one way in compare.
*/
export default function RlCompareView({
  runs,
  all,
  identity,
  subtitle,
  onBack,
  onChange,
}) {
  const [show, setShow] = useState("all");
  const [query, setQuery] = useState("");
  const [addAnchor, setAddAnchor] = useState(null);
  const base = runs[0];
  const last = runs.at(-1);
  /* Baseline against the latest run: the verdict and the Better / Worse counts. */
  const cmp = useMemo(() => compareRuns(base, last), [base, last]);
  const ids = runs.map((r) => r.id);
  const addable = all.filter((r) => r.way === base.way && !ids.includes(r.id));
  const inOrder = (list) =>
    [...list].sort((a, b) => Date.parse(a.startedAt) - Date.parse(b.startedAt));
  const setRuns = (list) => onChange(inOrder(list).map((r) => r.id));

  /* One row per scenario of the latest run, a cell per run, ordered by the
     latest run's change against the baseline, worst first. */
  const rows = cmp.rows.map((row) => ({
    ...row,
    cells: runs.map((r) => {
      const s = r.perScenario.find((x) => x.id === row.id) || null;
      const rate = rateOf(s);
      return {
        run: r,
        s,
        rate,
        delta: r === base ? null : deltaPts(rate, row.was),
      };
    }),
  }));
  const q = query.trim().toLowerCase();
  const shown = rows
    .filter((r) => show === "all" || r.change === show)
    .filter(
      (r) =>
        !q ||
        `${r.title} ${variantOfScenarioId(r.id) || ""}`
          .toLowerCase()
          .includes(q),
    );
  const changed = cmp.better + cmp.worse;
  const grid = `minmax(240px, 1fr) repeat(${runs.length}, 170px)`;

  return (
    <Stack spacing={2}>
      {/* ── header: back, what is compared, the runs ── */}
      <Box>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ mb: 1.5 }}
        >
          <Button
            variant="outlined"
            size="small"
            onClick={onBack}
            startIcon={
              <Iconify icon="solar:alt-arrow-left-linear" width={16} />
            }
            sx={{ flexShrink: 0, minWidth: 0 }}
          >
            Back to training runs
          </Button>
          <Box sx={{ height: 20, width: "1px", bgcolor: "divider" }} />
          <Box minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              Compare training runs
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.tertiary" }}
            >
              {[subtitle, RL_WAYS[base.way], `${cmp.rows.length} scenarios`]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
          </Box>
        </Stack>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ flexWrap: "wrap", rowGap: 1 }}
        >
          {runs.map((r, i) => {
            const id = identity.get(r.id);
            return (
              <Stack
                key={r.id}
                direction="row"
                alignItems="center"
                spacing={0.75}
                sx={{
                  pl: 1,
                  pr: runs.length > 2 ? 0.25 : 1,
                  py: 0.5,
                  borderRadius: "6px",
                  border: "1px solid",
                  borderColor: alpha(id.color, 0.35),
                  bgcolor: (t) =>
                    alpha(id.color, t.palette.mode === "dark" ? 0.12 : 0.06),
                }}
              >
                <CompareLetter letter={id.letter} color={id.color} />
                <Tooltip
                  arrow
                  title={`${r.name} · started ${dateTimeText(r.startedAt)} · ${r.passed}/${r.scored} passed`}
                >
                  <Typography
                    noWrap
                    sx={{ typography: "s3", fontWeight: 600, maxWidth: 220 }}
                  >
                    {r.name}
                    <Box
                      component="span"
                      sx={{ color: "text.secondary", fontWeight: 500 }}
                    >
                      {` · ${pctText(r.passRate)}`}
                    </Box>
                  </Typography>
                </Tooltip>
                {i === 0 && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    baseline
                  </Typography>
                )}
                {runs.length > 2 && (
                  <Tooltip arrow title="Remove from this comparison">
                    <IconButton
                      size="small"
                      aria-label={`Remove ${r.name}`}
                      onClick={() => setRuns(runs.filter((x) => x.id !== r.id))}
                    >
                      <Iconify
                        icon="solar:close-linear"
                        width={12}
                        sx={{ color: "text.tertiary" }}
                      />
                    </IconButton>
                  </Tooltip>
                )}
              </Stack>
            );
          })}
          {addable.length > 0 && (
            <Button
              variant="outlined"
              size="small"
              onClick={(e) => setAddAnchor(e.currentTarget)}
              startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
              sx={{ border: "1px dashed", borderColor: "divider" }}
            >
              Add run
            </Button>
          )}
          <Menu
            anchorEl={addAnchor}
            open={!!addAnchor}
            onClose={() => setAddAnchor(null)}
            slotProps={{ paper: { sx: { minWidth: 260, mt: 0.5 } } }}
          >
            {inOrder(addable).map((r) => {
              const id = identity.get(r.id);
              return (
                <MenuItem
                  key={r.id}
                  onClick={() => {
                    setAddAnchor(null);
                    setRuns([...runs, r]);
                  }}
                  sx={{ gap: 1, typography: "s2" }}
                >
                  {id && <CompareLetter letter={id.letter} color={id.color} />}
                  <Box sx={{ flex: 1, minWidth: 0 }}>{r.name}</Box>
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    {pctText(r.passRate)}
                  </Box>
                </MenuItem>
              );
            })}
          </Menu>
        </Stack>
      </Box>

      {/* ── the verdict, in one line, like simulation Compare ── */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
          px: 1.5,
          minHeight: 44,
          flexWrap: "wrap",
        }}
      >
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {`${last.name} vs ${base.name}`}
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`Pass rate ${pctText(base.passRate)} → ${pctText(last.passRate)}`}
        </Typography>
        {ptsText(cmp.delta) && (
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 600,
              color: deltaColor(cmp.delta),
            }}
          >
            {ptsText(cmp.delta)}
          </Typography>
        )}
        <Box flex={1} />
        {[
          ["worse", `${cmp.worse} worse`, "status.danger.fg"],
          ["better", `${cmp.better} better`, "status.success.fg"],
        ].map(([id, text, color]) => (
          <Box
            key={id}
            component="button"
            type="button"
            onClick={() => setShow(id)}
            sx={{
              border: 0,
              p: 0,
              background: "none",
              cursor: "pointer",
              font: "inherit",
              typography: "s2",
              color: cmp[id] ? color : "text.tertiary",
              textDecoration: "underline",
            }}
          >
            {text}
          </Box>
        ))}
        <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
          {`${cmp.same} about the same · within ${SAME_WITHIN_PTS} pts`}
        </Typography>
      </Stack>

      <FoldableChartCard title="Pass rate over time">
        <Box sx={{ p: 1.5 }}>
          <PassRateChart
            lines={[...runs].reverse().map((r) => ({
              name: r.name,
              series: r.series,
              dashed: r !== last,
            }))}
            rounds={
              Math.max(...runs.map((r) => r.rounds?.at(-1)?.round || 0)) ||
              undefined
            }
          />
        </Box>
      </FoldableChartCard>

      {/* ── one row per scenario, a column per run ── */}
      <Box
        sx={{
          border: 1,
          borderColor: "divider",
          borderRadius: "8px",
          overflow: "hidden",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 2, py: 1.25, borderBottom: 1, borderColor: "divider" }}
        >
          <Typography
            sx={{
              typography: "s2",
              color: "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {`${changed} changed vs ${base.name} · numbers for each run vs ${base.name}`}
          </Typography>
          <TextField
            size="small"
            placeholder="Search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            inputProps={{ "aria-label": "Search scenarios" }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify icon="eva:search-fill" width={16} />
                </InputAdornment>
              ),
            }}
            sx={{
              width: 220,
              "& .MuiInputBase-root": { height: 32, typography: "s2" },
            }}
          />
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
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: grid,
              alignItems: "center",
              px: 2,
              minHeight: 36,
              borderBottom: 1,
              borderColor: "divider",
            }}
          >
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Scenario
            </Typography>
            {runs.map((r) => {
              const id = identity.get(r.id);
              const worse =
                r === base
                  ? 0
                  : rows.filter((row) => {
                      const c = row.cells.find((x) => x.run === r);
                      return c?.delta != null && c.delta <= -SAME_WITHIN_PTS;
                    }).length;
              return (
                <Stack
                  key={r.id}
                  direction="row"
                  alignItems="center"
                  justifyContent="flex-end"
                  spacing={0.75}
                  sx={{ minWidth: 0 }}
                >
                  <CompareLetter
                    letter={id.letter}
                    color={id.color}
                    size={18}
                  />
                  <Typography
                    noWrap
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {r.name}
                  </Typography>
                  {worse > 0 && (
                    <Tooltip
                      arrow
                      title={`${worse} scenarios worse than ${base.name}`}
                    >
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "status.danger.fg",
                          flexShrink: 0,
                        }}
                      >
                        {`▼${worse}`}
                      </Typography>
                    </Tooltip>
                  )}
                </Stack>
              );
            })}
          </Box>
          {shown.map((row) => (
            <Box
              key={row.id}
              sx={{
                display: "grid",
                gridTemplateColumns: grid,
                alignItems: "center",
                px: 2,
                minHeight: 48,
                borderBottom: 1,
                borderColor: "divider",
                "&:last-of-type": { borderBottom: 0 },
              }}
            >
              <Box sx={{ minWidth: 0, py: 0.75 }}>
                <Typography noWrap sx={{ typography: "s2", fontWeight: 500 }}>
                  {row.title}
                </Typography>
                {row.variant && (
                  <Typography
                    noWrap
                    sx={{ typography: "s3", color: "text.tertiary" }}
                  >
                    {row.variant}
                  </Typography>
                )}
              </Box>
              {row.cells.map((c) => (
                <Tooltip
                  key={c.run.id}
                  arrow
                  title={
                    c.s
                      ? `${c.s.passed}/${c.s.scored} passed`
                      : "Not in this run"
                  }
                >
                  <Typography
                    sx={{
                      typography: "s2",
                      textAlign: "right",
                      fontVariantNumeric: "tabular-nums",
                      color: c.rate == null ? "text.tertiary" : "text.primary",
                    }}
                  >
                    {pctText(c.rate)}
                    {c.delta != null && c.delta !== 0 && (
                      <Box
                        component="span"
                        sx={{
                          ml: 0.75,
                          typography: "s3",
                          color: deltaColor(c.delta),
                        }}
                      >
                        {`${arrow(c.delta)}${Math.abs(c.delta)}`}
                      </Box>
                    )}
                  </Typography>
                </Tooltip>
              ))}
            </Box>
          ))}
          {!shown.length && (
            <Typography
              sx={{ typography: "s2", color: "text.tertiary", px: 2, py: 2 }}
            >
              {q
                ? "No scenario matches."
                : show === "worse"
                  ? "No scenario got worse."
                  : "No scenario got better."}
            </Typography>
          )}
        </Box>
      </Box>
    </Stack>
  );
}
RlCompareView.propTypes = {
  /* The runs compared, earliest first: the first is the baseline. */
  runs: PropTypes.array.isRequired,
  /* Every training run here, for Add run (same way in only). */
  all: PropTypes.array.isRequired,
  /* Each run's badge: Map id → { letter, color }. */
  identity: PropTypes.instanceOf(Map).isRequired,
  /* What every run shares (the locked release), said once. */
  subtitle: PropTypes.string,
  onBack: PropTypes.func.isRequired,
  /* The new set of run ids, earliest first. */
  onChange: PropTypes.func.isRequired,
};
