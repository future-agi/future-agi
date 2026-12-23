import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  IconButton,
  InputAdornment,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { EmptyState, neutralCheckboxSx } from "../../components/primitives";
import { SAME_WITHIN_PTS, compareRuns, deltaPts } from "../../_mock/rlRuns";
import { dateTimeText, pctText } from "./rlFormat";
import { kindOf, rlCompareRowsOf } from "./rlCompare";
import {
  RL_COMPARE_COPY,
  RL_COMPARE_MAX,
  RL_RUNS_COPY,
  pct,
  pts,
} from "./rlCopy";

const COPY = RL_COMPARE_COPY;

const rateOf = (s) => (s && s.scored ? s.passed / s.scored : null);
const RUN_W = 132;
const GAP = 12;

/*
  Training runs side by side in simulation Compare's frame (user, 9 Dec):
  the same header, run chips, Add run, saved views, Display and Actions, the
  same verdict line, Charts toggle and search. The cells stay training's: a
  run's pass rate over its attempts and its change against the baseline (the
  earliest run). Only runs of one way in compare.
*/
export default function RlCompareView({
  runs,
  all,
  identity,
  tests,
  onBack,
  onChange,
}) {
  const [query, setQuery] = useState("");
  const [only, setOnly] = useState(null);
  const [addAnchor, setAddAnchor] = useState(null);
  const [addStaging, setAddStaging] = useState([]);

  const base = runs[0];
  const last = runs.at(-1);
  /* Baseline against the latest run: the verdict and the order. */
  const cmp = useMemo(() => compareRuns(base, last), [base, last]);
  const ids = runs.map((r) => r.id);
  const addable = all.filter((r) => r.way === base.way && !ids.includes(r.id));
  const full = runs.length >= RL_COMPARE_MAX;
  const heldOutOf = (run) =>
    (tests || []).find((t) => t.run.id === run.id)?.result?.rate ?? null;
  // Base against the latest run, on training and on held-out scenarios.
  const scores = [
    {
      id: "training",
      label: COPY.scores.training,
      from: base.passRate,
      to: last.passRate,
    },
    {
      id: "heldOut",
      label: COPY.scores.heldOut,
      from: heldOutOf(base),
      to: heldOutOf(last),
    },
  ].map((row) => {
    const change = deltaPts(row.to, row.from);
    const verdict =
      change == null || Math.abs(change) < SAME_WITHIN_PTS
        ? "not enough to tell"
        : change > 0
          ? "improved"
          : "worse";
    return { ...row, change, verdict };
  });
  // Held-out decides when it has a verdict; training otherwise.
  const lead =
    scores[1].verdict !== "not enough to tell" ? scores[1] : scores[0];
  const inOrder = (list) =>
    [...list].sort((a, b) => Date.parse(a.startedAt) - Date.parse(b.startedAt));
  const setRuns = (list) => onChange(inOrder(list).map((r) => r.id));

  /* ── Add run: pick several, add in one go ── */
  const openAddMenu = (el) => {
    setAddStaging([]);
    setAddAnchor(el);
  };
  const closeAddMenu = () => {
    setAddStaging([]);
    setAddAnchor(null);
  };
  const toggleAddStaging = (id) =>
    setAddStaging((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  const commitAdd = () => {
    if (addStaging.length)
      setRuns([...runs, ...addable.filter((r) => addStaging.includes(r.id))]);
    closeAddMenu();
  };

  /* One row per scenario of the latest run, a cell per run, each read
     against the baseline. */
  const allRows = useMemo(
    () =>
      cmp.rows.map((row) => {
        const cells = runs.map((r) => {
          const s = r.perScenario.find((x) => x.id === row.id) || null;
          const rate = rateOf(s);
          return {
            run: r,
            s,
            rate,
            delta: r === base ? null : deltaPts(rate, row.was),
          };
        });
        return {
          ...row,
          cells,
          kinds: Object.fromEntries(
            cells.map((c) => [c.run.id, kindOf(c.delta)]),
          ),
        };
      }),
    [cmp, runs, base],
  );
  const counts = useMemo(() => {
    const out = {};
    allRows.forEach((row) =>
      Object.entries(row.kinds).forEach(([id, k]) => {
        if (!k) return;
        out[id] = out[id] || { better: 0, worse: 0 };
        out[id][k] += 1;
      }),
    );
    return out;
  }, [allRows]);
  const rows = rlCompareRowsOf(allRows, {
    query,
    only,
    sort: "changed",
    lastId: last.id,
  });
  const changed = cmp.better + cmp.worse;
  const rowPad = 1.25;
  const rowGrid = {
    display: "grid",
    gridTemplateColumns: `minmax(180px, 1fr) repeat(${runs.length}, ${RUN_W}px)`,
    columnGap: `${GAP}px`,
    alignItems: "center",
    px: 2.5,
  };

  return (
    <Stack>
      {/* ── header: what you are looking at, then what you can do to it ── */}
      <Box
        sx={{
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 2, pt: 1.5, pb: 1 }}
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
            {COPY.back}
          </Button>
          <Box
            sx={{ height: 20, width: "1px", bgcolor: "divider", flexShrink: 0 }}
          />
          <Box minWidth={0}>
            <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
              {COPY.title}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
              {COPY.subtitle(RL_RUNS_COPY.kinds[base.way], cmp.rows.length)}
            </Typography>
          </Box>
          <Box flex={1} />
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 2, pb: 1.5, flexWrap: "wrap", rowGap: 1 }}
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
                      {` · ${pct(r.passRate)}`}
                    </Box>
                  </Typography>
                </Tooltip>
                {i === 0 && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {COPY.baseline}
                  </Typography>
                )}
                {runs.length > 2 && (
                  <Tooltip arrow title={COPY.remove}>
                    <IconButton
                      size="small"
                      aria-label={COPY.removeRun(r.name)}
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
            <Tooltip arrow title={full ? COPY.full : ""}>
              <span>
                <Button
                  variant="outlined"
                  size="small"
                  disabled={full}
                  onClick={(e) => openAddMenu(e.currentTarget)}
                  startIcon={
                    <Iconify icon="solar:add-circle-linear" width={16} />
                  }
                  sx={{
                    border: "1px dashed",
                    borderColor: "divider",
                    color: "text.primary",
                  }}
                >
                  {COPY.addRun}
                </Button>
              </span>
            </Tooltip>
          )}
        </Stack>
      </Box>

      <Menu
        open={!!addAnchor}
        anchorEl={addAnchor}
        onClose={closeAddMenu}
        slotProps={{ paper: { sx: { maxHeight: 480, minWidth: 340 } } }}
      >
        {inOrder(addable).map((r) => {
          const id = identity.get(r.id);
          const picked = addStaging.includes(r.id);
          return (
            <MenuItem
              key={r.id}
              sx={{ typography: "s2", gap: 0.5, py: 0.75 }}
              onClick={() => toggleAddStaging(r.id)}
              selected={picked}
              disabled={
                !picked && runs.length + addStaging.length >= RL_COMPARE_MAX
              }
            >
              <Checkbox
                size="small"
                checked={picked}
                tabIndex={-1}
                sx={{
                  p: 0.5,
                  mr: 0.5,
                  pointerEvents: "none",
                  ...neutralCheckboxSx,
                }}
              />
              {id && (
                <Box
                  component="span"
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    bgcolor: id.color,
                    flexShrink: 0,
                  }}
                />
              )}
              <Box component="span" sx={{ flex: 1, minWidth: 0, ml: 1 }}>
                {r.name}
              </Box>
              <Box
                component="span"
                sx={{
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                  whiteSpace: "nowrap",
                }}
              >
                {`${pctText(r.passRate)} ${r.passed}/${r.scored}`}
              </Box>
            </MenuItem>
          );
        })}
        <Box
          sx={{
            position: "sticky",
            bottom: 0,
            borderTop: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            px: 1.5,
            py: 1,
            mt: 0.5,
            display: "flex",
            alignItems: "center",
            gap: 1,
          }}
        >
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}
          >
            {addStaging.length
              ? `${addStaging.length} selected`
              : "Pick runs to add"}
          </Typography>
          <Button
            size="small"
            onClick={closeAddMenu}
            sx={{ color: "text.secondary" }}
          >
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!addStaging.length}
            onClick={commitAdd}
          >
            Add {addStaging.length || ""}
          </Button>
        </Box>
      </Menu>

      <Box sx={{ p: 2 }}>
        {/* ── the verdict, then each score from base to latest ── */}
        <Box
          sx={{
            mb: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            px: 2,
            py: 1.25,
          }}
        >
          <Typography sx={{ typography: "s1", fontWeight: 600, mb: 0.75 }}>
            {COPY.verdicts[lead.id][lead.verdict]}
          </Typography>
          {scores.map((row) => (
            <Stack
              key={row.id}
              direction="row"
              alignItems="baseline"
              spacing={1.5}
              sx={{ py: 0.25 }}
            >
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.tertiary",
                  width: 120,
                  flexShrink: 0,
                }}
              >
                {row.label}
              </Typography>
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.primary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {row.from == null && row.to == null
                  ? COPY.notScored
                  : `${pct(row.from)} → ${pct(row.to)}`}
              </Typography>
              <Typography
                sx={{
                  typography: "s2",
                  fontWeight: 500,
                  fontVariantNumeric: "tabular-nums",
                  color:
                    row.verdict === "improved"
                      ? "status.success.fg"
                      : row.verdict === "worse"
                        ? "status.danger.fg"
                        : "text.tertiary",
                }}
              >
                {row.verdict === "not enough to tell"
                  ? COPY.notEnough
                  : pts(row.change)}
              </Typography>
            </Stack>
          ))}
        </Box>

        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
            overflow: "clip",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={2}
            sx={{ px: 2.5, py: 1.25 }}
          >
            <TextField
              size="small"
              placeholder={COPY.search}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              inputProps={{ "aria-label": COPY.search }}
              sx={{ width: 280, flexShrink: 0 }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon="eva:search-fill"
                      width={16}
                      sx={{ color: "text.disabled" }}
                    />
                  </InputAdornment>
                ),
              }}
            />
            <Typography
              noWrap
              sx={{
                flex: 1,
                minWidth: 0,
                textAlign: "right",
                typography: "s2",
                color: "text.secondary",
              }}
            >
              {COPY.changedVs(changed, base.name)}
              {rows.length !== allRows.length &&
                ` · ${COPY.showing(rows.length)}`}
            </Typography>
          </Stack>

          <Box sx={{ overflowX: "auto" }}>
            <Box
              sx={{
                ...rowGrid,
                py: 1,
                borderTop: "1px solid",
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Head>{COPY.scenario}</Head>
              {runs.map((r, i) => {
                const id = identity.get(r.id);
                const n = counts[r.id] || { better: 0, worse: 0 };
                return (
                  <Stack
                    key={r.id}
                    direction="row"
                    alignItems="center"
                    spacing={0.75}
                    sx={{ minWidth: 0 }}
                  >
                    <Box
                      component="span"
                      sx={{
                        width: 8,
                        height: 8,
                        borderRadius: "50%",
                        bgcolor: id.color,
                        flexShrink: 0,
                      }}
                    />
                    <Tooltip
                      arrow
                      title={i === 0 ? `${r.name} · ${COPY.baseline}` : r.name}
                    >
                      <Typography
                        noWrap
                        sx={{
                          typography: "s2",
                          fontWeight: 500,
                          color: "text.secondary",
                        }}
                      >
                        {r.name}
                      </Typography>
                    </Tooltip>
                    {r === last &&
                      i > 0 &&
                      [
                        ["better", "▲", "status.success.fg"],
                        ["worse", "▼", "status.danger.fg"],
                      ]
                        .filter(([kind]) => n[kind] > 0)
                        .map(([kind, mark, color]) => {
                          const on =
                            only?.runId === r.id && only?.kind === kind;
                          return (
                            <Tooltip
                              key={kind}
                              arrow
                              title={`${n[kind]} ${kind} vs ${base.name} · show only these`}
                            >
                              <ButtonBase
                                onClick={() =>
                                  setOnly(on ? null : { runId: r.id, kind })
                                }
                                sx={{
                                  typography: "s3",
                                  fontWeight: 600,
                                  px: 0.25,
                                  borderRadius: "4px",
                                  color,
                                  bgcolor: on
                                    ? "action.selected"
                                    : "transparent",
                                  fontVariantNumeric: "tabular-nums",
                                  flexShrink: 0,
                                }}
                              >
                                {`${mark}${n[kind]}`}
                              </ButtonBase>
                            </Tooltip>
                          );
                        })}
                  </Stack>
                );
              })}
            </Box>

            {only && (
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                sx={{
                  px: 2.5,
                  py: 0.75,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {`Only ${runs.find((r) => r.id === only.runId)?.name || ""} ${only.kind}`}
                </Typography>
                <ButtonBase
                  onClick={() => setOnly(null)}
                  sx={{
                    typography: "s3",
                    color: "primary.main",
                    fontWeight: 600,
                  }}
                >
                  Clear
                </ButtonBase>
              </Stack>
            )}

            {rows.length === 0 ? (
              <EmptyState
                icon="solar:filter-linear"
                title={COPY.noMatch}
                body={COPY.noMatchBody}
              />
            ) : (
              rows.map((row) => (
                <Box
                  key={row.id}
                  sx={{
                    ...rowGrid,
                    py: rowPad,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                    "&:last-of-type": { borderBottom: 0 },
                  }}
                >
                  <Box minWidth={0}>
                    <Typography
                      noWrap
                      title={row.title}
                      sx={{ typography: "s2", fontWeight: 600 }}
                    >
                      {row.title}
                    </Typography>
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
                        noWrap
                        sx={{
                          typography: "s2",
                          fontVariantNumeric: "tabular-nums",
                          minWidth: 0,
                          color:
                            c.rate == null ? "text.tertiary" : "text.primary",
                        }}
                      >
                        {pctText(c.rate)}
                      </Typography>
                    </Tooltip>
                  ))}
                </Box>
              ))
            )}
          </Box>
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
  /* Each run's colour: Map id → { letter, color }. */
  identity: PropTypes.instanceOf(Map).isRequired,
  /* testResultsOf rows: each run's held-out score. */
  tests: PropTypes.array,
  onBack: PropTypes.func.isRequired,
  /* The new set of run ids, earliest first. */
  onChange: PropTypes.func.isRequired,
};

/* Same as simulation Compare's run-column headers. */
function Head({ children, sx, noWrap, title }) {
  return (
    <Typography
      noWrap={noWrap}
      title={title}
      sx={{ typography: "s2", fontWeight: 500, color: "text.secondary", ...sx }}
    >
      {children}
    </Typography>
  );
}
Head.propTypes = {
  children: PropTypes.node,
  sx: PropTypes.object,
  noWrap: PropTypes.bool,
  title: PropTypes.string,
};
