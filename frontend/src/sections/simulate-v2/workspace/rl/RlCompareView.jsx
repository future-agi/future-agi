import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { alpha } from "@mui/material/styles";
import { useSnackbar } from "notistack";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  EmptyState,
  SectionCard,
  neutralCheckboxSx,
} from "../../components/primitives";
import CompareActions, {
  CompareSearchBar,
  SavedViews,
} from "../../run/CompareControls";
import CompareLetter from "../../run/CompareLetter";
import CompareVerdictLabel from "../../run/CompareVerdictLabel";
import {
  ROW_HEIGHTS,
  snapshotsEqual,
  viewSnapshot,
} from "../../_mock/compareView";
import {
  RL_WAYS,
  SAME_WITHIN_PTS,
  compareRuns,
  deltaPts,
} from "../../_mock/rlRuns";
import { PassRateChart } from "./RlParts";
import { dateTimeText, deltaColor, pctText, ptsText } from "./rlFormat";
import {
  RL_COMPARE_CHARTS,
  RL_COMPARE_COLUMNS,
  RL_COMPARE_SORTS,
  kindOf,
  newRlViewId,
  readRlDefaultView,
  readRlViews,
  rlCompareRowsOf,
  rlComparePayload,
  rlDefaultView,
  rlVerdictOf,
  writeRlDefaultView,
  writeRlViews,
} from "./rlCompare";

const rateOf = (s) => (s && s.scored ? s.passed / s.scored : null);
const arrow = (d) => (d > 0 ? "▲" : "▼");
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
  subtitle,
  onBack,
  onChange,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const [query, setQuery] = useState("");
  const [only, setOnly] = useState(null);
  const [chartOpen, setChartOpen] = useState(false);
  const [addAnchor, setAddAnchor] = useState(null);
  const [addStaging, setAddStaging] = useState([]);
  const [savedViews, setSavedViews] = useState(readRlViews);
  const [activeViewId, setActiveViewId] = useState(null);
  const [defaultShape, setDefaultShape] = useState(readRlDefaultView);
  const [viewOverride, setViewOverride] = useState(null);
  const view = viewOverride || defaultShape;

  const base = runs[0];
  const last = runs.at(-1);
  /* Baseline against the latest run: the verdict and the order. */
  const cmp = useMemo(() => compareRuns(base, last), [base, last]);
  const verdict = rlVerdictOf(cmp);
  const ids = runs.map((r) => r.id);
  const addable = all.filter((r) => r.way === base.way && !ids.includes(r.id));
  const inOrder = (list) =>
    [...list].sort((a, b) => Date.parse(a.startedAt) - Date.parse(b.startedAt));
  const setRuns = (list) => onChange(inOrder(list).map((r) => r.id));

  /* ── saved views (this browser) ── */
  const activeView = savedViews.find((v) => v.id === activeViewId) || null;
  const snapshot = viewSnapshot([], view);
  const dirty = !snapshotsEqual(
    snapshot,
    activeView ? activeView.config : viewSnapshot([], defaultShape),
  );
  const storeViews = (next) => {
    setSavedViews(next);
    writeRlViews(next);
  };
  const applyView = (id) => {
    const v = savedViews.find((x) => x.id === id);
    setViewOverride(v ? { ...v.config.view } : null);
    setActiveViewId(id);
  };
  const saveView = (name) => {
    const id = newRlViewId(name, savedViews);
    storeViews([...savedViews, { id, name, config: snapshot }]);
    setActiveViewId(id);
    enqueueSnackbar(`View “${name}” saved`, { variant: "success" });
  };
  const updateView = (id) => {
    storeViews(
      savedViews.map((v) => (v.id === id ? { ...v, config: snapshot } : v)),
    );
    enqueueSnackbar("View updated", { variant: "success" });
  };
  const renameView = (id, name) =>
    storeViews(savedViews.map((v) => (v.id === id ? { ...v, name } : v)));
  const deleteView = (id) => {
    storeViews(savedViews.filter((v) => v.id !== id));
    if (id === activeViewId) setActiveViewId(null);
  };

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
    sort: view.sort,
    lastId: last.id,
  });
  const changed = cmp.better + cmp.worse;
  const rowPad = ROW_HEIGHTS.find((h) => h.id === view.rowHeight)?.py ?? 1.5;
  const rowGrid = {
    display: "grid",
    gridTemplateColumns: `minmax(180px, 1fr) repeat(${runs.length}, ${RUN_W}px)`,
    columnGap: `${GAP}px`,
    alignItems: "center",
    px: 2.5,
  };

  const exportComparison = () => {
    const url = URL.createObjectURL(
      new Blob(
        [
          JSON.stringify(
            rlComparePayload({ runs, cmp, verdict, rows }),
            null,
            2,
          ),
        ],
        { type: "application/json" },
      ),
    );
    const a = document.createElement("a");
    a.href = url;
    a.download = "training-runs-compare.json";
    a.click();
    URL.revokeObjectURL(url);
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
            Back to training runs
          </Button>
          <Box
            sx={{ height: 20, width: "1px", bgcolor: "divider", flexShrink: 0 }}
          />
          <Box minWidth={0}>
            <Typography noWrap sx={{ typography: "m2", fontWeight: 600 }}>
              Compare training runs
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {[subtitle, RL_WAYS[base.way], `${cmp.rows.length} scenarios`]
                .filter(Boolean)
                .join(" · ")}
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
              onClick={(e) => openAddMenu(e.currentTarget)}
              startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
              sx={{ border: "1px dashed", borderColor: "divider" }}
            >
              Add run
            </Button>
          )}

          <Box flex={1} />

          <SavedViews
            views={savedViews}
            activeId={activeViewId}
            dirty={dirty}
            onApply={applyView}
            onSave={saveView}
            onUpdate={updateView}
            onRename={renameView}
            onDelete={deleteView}
          />

          <CompareActions
            groupBy={false}
            filter={false}
            views={[]}
            sorts={RL_COMPARE_SORTS}
            columns={RL_COMPARE_COLUMNS}
            charts={RL_COMPARE_CHARTS}
            view={view}
            onView={setViewOverride}
            onSaveDefault={() => {
              setDefaultShape(view);
              writeRlDefaultView(view);
              enqueueSnackbar("Saved as the default view for training runs", {
                variant: "success",
              });
            }}
            onResetView={() => {
              setDefaultShape(rlDefaultView());
              setViewOverride(null);
              writeRlDefaultView(null);
            }}
            onExport={exportComparison}
            onCopyLink={() => {
              navigator.clipboard?.writeText(window.location.href);
              enqueueSnackbar("Link copied", { variant: "success" });
            }}
          />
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
              {id && <CompareLetter letter={id.letter} color={id.color} />}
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
        {/* ── the verdict, in simulation Compare's line ── */}
        <Box
          sx={{
            mb: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
            overflow: "hidden",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.25}
            sx={{ px: 2, py: 1, flexWrap: "wrap", rowGap: 0.75 }}
          >
            <CompareVerdictLabel
              label={verdict}
              tip={`${verdict.note} ${last.name} against ${base.name}.`}
            />
            {ptsText(cmp.delta) && (
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 600,
                  fontVariantNumeric: "tabular-nums",
                  color:
                    verdict.id === "regressed"
                      ? "status.danger.fg"
                      : "text.primary",
                }}
              >
                {ptsText(cmp.delta)}
              </Typography>
            )}
            <Tooltip
              arrow
              title={`Within ±${SAME_WITHIN_PTS} pts counts as about the same.`}
            >
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  fontVariantNumeric: "tabular-nums",
                  cursor: "default",
                  borderBottom: "1px dotted",
                  borderColor: "text.disabled",
                }}
              >
                {`pass rate ${pctText(base.passRate)} → ${pctText(last.passRate)} · ${cmp.worse} worse · ${cmp.better} better · ${cmp.same} about the same`}
              </Typography>
            </Tooltip>
          </Stack>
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
          {view.showChart && (
            <SectionCard
              title="Pass rate over time"
              sx={{
                border: "none",
                borderRadius: 0,
                bgcolor: "transparent",
                "& > :first-of-type": {
                  py: 0.75,
                  ...(!chartOpen && { borderBottom: "none" }),
                },
              }}
              action={
                <IconButton
                  size="small"
                  aria-label={
                    chartOpen
                      ? "Hide pass rate over time"
                      : "Show pass rate over time"
                  }
                  aria-expanded={chartOpen}
                  onClick={() => setChartOpen((o) => !o)}
                >
                  <Iconify
                    icon={
                      chartOpen
                        ? "solar:alt-arrow-up-linear"
                        : "solar:alt-arrow-down-linear"
                    }
                    width={16}
                    sx={{ color: "text.tertiary" }}
                  />
                </IconButton>
              }
            >
              {chartOpen && (
                <Box sx={{ px: 1.5, pt: 0.5, pb: 1.5 }}>
                  <PassRateChart
                    lines={[...runs].reverse().map((r) => ({
                      name: r.name,
                      series: r.series,
                      dashed: r !== last,
                    }))}
                    rounds={
                      Math.max(
                        ...runs.map((r) => r.rounds?.at(-1)?.round || 0),
                      ) || undefined
                    }
                  />
                </Box>
              )}
            </SectionCard>
          )}

          <Stack
            direction="row"
            alignItems="center"
            spacing={2}
            sx={{
              px: 2.5,
              py: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <CompareSearchBar
              query={query}
              onQuery={setQuery}
              view={view}
              onView={setViewOverride}
              showDiff={false}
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
              {`${changed} changed vs ${base.name}`}
              {rows.length !== allRows.length && ` · showing ${rows.length}`}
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
              <Head>Scenario</Head>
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
                    <CompareLetter letter={id.letter} color={id.color} />
                    <Tooltip
                      arrow
                      title={i === 0 ? `${r.name} · baseline` : r.name}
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
                    {i > 0 &&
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
                title="No scenarios match"
                body="Clear the search or the ▲/▼ pick."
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
                        {view.columns?.delta &&
                          c.delta != null &&
                          c.delta !== 0 && (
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
                        {view.columns?.attempts && c.s && (
                          <Box
                            component="span"
                            sx={{
                              ml: 0.75,
                              typography: "s3",
                              color: "text.disabled",
                            }}
                          >
                            {`${c.s.passed}/${c.s.scored}`}
                          </Box>
                        )}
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
  /* Each run's badge: Map id → { letter, color }. */
  identity: PropTypes.instanceOf(Map).isRequired,
  /* What every run shares (the locked release), said once. */
  subtitle: PropTypes.string,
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
