import PropTypes from "prop-types";
import { Fragment, useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import {
  Box,
  Button,
  Checkbox,
  IconButton,
  InputAdornment,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TableSortLabel,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import EmptyContent from "src/components/empty-content";
import ListToolbar from "src/components/list-toolbar";
import { ConfirmDialog } from "src/components/custom-dialog";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import StatusBadge from "src/components/status-badge/StatusBadge";
import GroupHeaderLabel from "src/pages/dashboard/error-feed/components/GroupHeaderLabel";
import { paths } from "src/routes/paths";
import { clickable, focusRing } from "../../components/clickable";
import { neutralCheckboxSx } from "../../components/primitives";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { rlOverviewRowOf } from "../../_mock/rlOverview";
import {
  hideRunsPatch,
  previousRunOf,
  rlRunsOf,
  testResultsOf,
} from "../../_mock/rlRuns";
import { useSimStore } from "../../store";
import RlHeldOutCell from "./RlHeldOutCell";
import { RL_RUNS_COPY } from "./rlCopy";
import { TextLink } from "./RlParts";
import {
  EMPTY_FILTERS,
  STARTED_CHOICES,
  STATUS_CHOICES,
  TRAINS_CHOICES,
  compareReasonOf,
  filterRuns,
  groupRuns,
  isFiltering,
  sortRuns,
} from "./rlListModel";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  dateText,
  dateTimeText,
  pctText,
} from "./rlFormat";

const COLS = 9;
const compactInputSx = {
  "& .MuiInputBase-root": { typography: "s2", height: 32 },
  "& .MuiOutlinedInput-input": { py: 0 },
};
const selectSx = {
  ...compactInputSx,
  minWidth: 150,
  "& .MuiSelect-select": { typography: "s2", py: 0 },
};
const COLUMNS = [
  { id: "name", label: "Run" },
  { id: "trainsOn", label: "Trains on", sort: false },
  { id: "started", label: "Started" },
  { id: "attempts", label: "Attempts", num: true },
  {
    id: "training",
    label: "Training score",
    num: true,
    hint: "On tasks the trainer practises on. Can rise from memorising.",
  },
  {
    id: "heldOut",
    label: "Held-out score",
    hint: "On tasks the trainer never sees. The real measure of progress.",
  },
  { id: "status", label: "Status" },
];

/* A filter as a compact select, the Environments toolbar's pattern. */
function FilterSelect({ label, value, onChange, options }) {
  return (
    <TextField
      select
      size="small"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      inputProps={{ "aria-label": label }}
      SelectProps={{
        renderValue: (v) => options.find((o) => o.value === v)?.label || v,
      }}
      sx={selectSx}
    >
      {options.map((o) => (
        <MenuItem
          key={o.value}
          value={o.value}
          sx={{ typography: "s2", gap: 1.5 }}
        >
          <Box component="span" sx={{ flex: 1 }}>
            {o.label}
          </Box>
          {o.count != null && (
            <Box
              component="span"
              sx={{
                color: "text.subtitle",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {o.count}
            </Box>
          )}
        </MenuItem>
      ))}
    </TextField>
  );
}
FilterSelect.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.array.isRequired,
};

/*
  Simulate › RL training: every training run across your environments,
  grouped by environment the way Epochs groups epochs. Search and filters
  are the Environments toolbar. Your trainer starts runs, as on dev, so
  there's no page-wide start: each environment's row has Set up training,
  which opens its setup guide. A run's menu opens, compares or deletes it.
  `?empty=1` shows the page as it is before any run.
*/
/* Dev's EmptyState (simulate/environments/components/EmptyState), as its
   RL training page shows it with no environments: a muted icon tile, title
   and body. Ours adds Build environment, which opens the builder:
   Environments' ?tab=build (the page itself is the builder until there's an
   environment, then it's the drawer). */
function NoEnvironments({ onBuild }) {
  return (
    <Stack
      alignItems="center"
      justifyContent="center"
      spacing={1.5}
      sx={{ py: 8, px: 3, textAlign: "center" }}
    >
      <Box
        sx={{
          width: 40,
          height: 40,
          borderRadius: "8px",
          display: "grid",
          placeItems: "center",
          bgcolor: "background.neutral",
          color: "text.subtitle",
        }}
      >
        <Iconify icon="solar:tuning-2-linear" width={18} />
      </Box>
      <Box>
        <Typography sx={{ typography: "s1_2", fontWeight: 600 }}>
          No chat environments yet
        </Typography>
        <Typography
          sx={{
            typography: "s1",
            color: "text.subtitle",
            maxWidth: 420,
            mt: 0.5,
          }}
        >
          RL training runs on chat environments. Build one in Environment.
        </Typography>
      </Box>
      <Button
        size="small"
        variant="contained"
        color="primary"
        onClick={onBuild}
        startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
      >
        Build environment
      </Button>
    </Stack>
  );
}

NoEnvironments.propTypes = { onBuild: PropTypes.func.isRequired };

export default function RlTrainingList() {
  const { state, dispatch } = useSimStore();
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const [params] = useSearchParams();
  /* Demo: the page before any training, without touching saved runs. */
  const [emptySince] = useState(() =>
    params.get("empty") === "1" ? Date.now() : null,
  );

  const [now, setNow] = useState(() => Date.now());
  const [closed, setClosed] = useState(() => new Set());
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [sort, setSort] = useState({ by: "started", desc: true });
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(10);
  const [selected, setSelected] = useState([]);
  const [menuFor, setMenuFor] = useState(null);
  const [confirm, setConfirm] = useState(null); /* { kind, rows } */

  const envs = useMemo(
    // Every environment, voice too, as dev's workspace/runs/ lists them: a
    // voice one is refused when a trainer starts, and its setup says why.
    () => state.myEnvironments || [],
    [state.myEnvironments],
  );
  const perEnv = useMemo(
    () =>
      envs.map((env) => {
        const envState = state.byEnv[env.id] || {};
        const runs = rlRunsOf(env, envState, now).filter(
          (r) => emptySince == null || Date.parse(r.startedAt) >= emptySince,
        );
        const tests = testResultsOf(env, envState, runs, now);
        const overview = rlOverviewRowOf(env, envState, now);
        return { env, envState, runs, tests, overview };
      }),
    [envs, state.byEnv, now, emptySince],
  );
  const allRows = useMemo(
    () =>
      perEnv.flatMap(({ env, envState, runs, tests, overview }) =>
        runs.map((run) => ({
          id: `${env.id}:${run.id}`,
          env,
          envState,
          run,
          runs,
          overview,
          test: tests.find((t) => t.run.id === run.id) || null,
        })),
      ),
    [perEnv],
  );
  const anyRunning = allRows.some((r) => r.run.status === "Running");
  /* Running runs climb live; otherwise the clock only brings new runs in. */
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), anyRunning ? 5000 : 30000);
    return () => clearInterval(t);
  }, [anyRunning]);

  const filtering = isFiltering(query, filters);
  const shown = useMemo(
    () => sortRuns(filterRuns(allRows, query, filters, now), sort),
    [allRows, query, filters, now, sort],
  );
  const pages = Math.max(1, Math.ceil(shown.length / pageSize));
  const at = Math.min(page, pages - 1);
  const pageRows = shown.slice(at * pageSize, (at + 1) * pageSize);
  const groups = groupRuns(pageRows);
  /* Environments with nothing yet keep one quiet row with their next step,
     after the runs — only when nothing is filtered. */
  const idle =
    !filtering && at === pages - 1 ? perEnv.filter((g) => !g.runs.length) : [];

  const toggle = (id) =>
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const setFilter = (k) => (v) => {
    setFilters((f) => ({ ...f, [k]: v }));
    setPage(0);
  };
  const sortBy = (id) =>
    setSort((s) =>
      s.by === id ? { by: id, desc: !s.desc } : { by: id, desc: id !== "name" },
    );

  const envPath = (envId) =>
    paths.dashboard.simulate.environmentStep(envId, "rl-training");
  const openRun = (r) =>
    navigate(`${envPath(r.env.id)}?rlRun=${encodeURIComponent(r.run.id)}`);
  // Oldest first, as the environment's compare reads them.
  const compare = (rows) =>
    navigate(
      `${envPath(rows[0].env.id)}?rlCompare=${[...rows]
        .sort(
          (x, y) => Date.parse(x.run.startedAt) - Date.parse(y.run.startedAt),
        )
        .map((r) => encodeURIComponent(r.run.id))
        .join(",")}`,
    );
  // The environment's RL training drawer: how to point a trainer at it.
  const openSetup = (envId) =>
    navigate(
      `${paths.dashboard.simulate.environmentStep(envId, "overview")}?rlSetup=1`,
    );
  const patchEnv = (envId, patch) =>
    dispatch({ type: "patchEnvState", envId, patch });

  /* Selection: compare takes two of one environment and one way in. */
  const picked = allRows.filter((r) => selected.includes(r.id));
  const pickRow = (id) =>
    setSelected((ids) =>
      ids.includes(id) ? ids.filter((x) => x !== id) : [...ids, id],
    );
  const pageIds = pageRows.map((r) => r.id);
  const allPicked =
    pageIds.length > 0 && pageIds.every((id) => selected.includes(id));
  const somePicked = pageIds.some((id) => selected.includes(id));
  const compareWhy = compareReasonOf(picked);
  const deletable = picked.filter((r) => r.run.status !== "Running");

  const remove = (rows) => {
    const byEnv = {};
    rows.forEach((r) => {
      byEnv[r.env.id] = [...(byEnv[r.env.id] || []), r.run.id];
    });
    Object.entries(byEnv).forEach(([envId, ids]) =>
      patchEnv(envId, hideRunsPatch(state.byEnv[envId], ids)),
    );
    setSelected([]);
    enqueueSnackbar(
      rows.length === 1
        ? `${rows[0].run.name} deleted`
        : `${rows.length} runs deleted`,
      { variant: "info" },
    );
  };

  // Each environment's way in: its setup guide, beside its group name.
  const setupLink = (env) => (
    <Box
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
      sx={{ ml: "auto", pl: 2, flexShrink: 0 }}
    >
      <TextLink
        onClick={() => openSetup(env.id)}
        aria-label={`Set up training on ${env.name}`}
        sx={{ typography: "s3", color: "text.secondary" }}
      >
        Set up training
      </TextLink>
    </Box>
  );

  const lockText = (env, envState, overview) =>
    overview.lockedAt
      ? `${envLabelOf(env, envState, overview.lockedVersion)} · locked ${dateText(overview.lockedAt)}`
      : "Not locked";

  const active = menuFor?.row || null;
  const activePrev = active ? previousRunOf(active.runs, active.run) : null;
  const menuItems = active
    ? [
        {
          label: "Open",
          icon: "solar:arrow-right-linear",
          onClick: () => openRun(active),
        },
        {
          label: activePrev ? `Compare with ${activePrev.name}` : "Compare",
          icon: "solar:sort-horizontal-linear",
          disabled: !activePrev,
          why: "No earlier run of this kind to compare with",
          onClick: () =>
            compare([{ env: active.env, run: activePrev }, active]),
        },
        {
          label: "Delete",
          icon: "solar:trash-bin-trash-linear",
          danger: true,
          disabled: active.run.status === "Running",
          why: "Your trainer is still sending this run",
          onClick: () => setConfirm({ kind: "delete", rows: [active] }),
        },
      ]
    : [];

  const hasRuns = allRows.length > 0;

  const runRow = (r) => {
    const { run, env, envState, overview, test } = r;
    const isPicked = selected.includes(r.id);
    return (
      <TableRow
        key={r.id}
        hover
        selected={isPicked}
        {...clickable(() => openRun(r), { label: `Open ${run.name}` })}
        sx={{ cursor: "pointer", ...focusRing }}
      >
        <TableCell
          padding="checkbox"
          onClick={(e) => {
            e.stopPropagation();
            pickRow(r.id);
          }}
          sx={{ width: 36, pl: 1.5 }}
        >
          <Checkbox
            size="small"
            checked={isPicked}
            inputProps={{ "aria-label": `Select ${run.name}` }}
            sx={{ p: 0.5, pointerEvents: "none", ...neutralCheckboxSx }}
          />
        </TableCell>
        <TableCell sx={{ whiteSpace: "nowrap" }}>
          <Stack direction="row" alignItems="baseline" spacing={0.75}>
            <Typography
              sx={{ typography: "s2", fontWeight: 500, color: "text.primary" }}
            >
              {run.name}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {RL_RUNS_COPY.kinds[run.way]}
            </Typography>
          </Stack>
        </TableCell>
        <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
          {lockText(env, envState, overview)}
        </TableCell>
        <Tooltip arrow title={dateTimeText(run.startedAt)}>
          <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
            {dateText(run.startedAt)}
          </TableCell>
        </Tooltip>
        <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
          {run.attemptCount.toLocaleString()}
        </TableCell>
        <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
          <Box component="span" sx={{ color: "text.primary" }}>
            {pctText(run.passRate)}
          </Box>
          <Typography
            component="span"
            sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
          >
            {`${run.passed}/${run.scored}`}
          </Typography>
        </TableCell>
        <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
          <RlHeldOutCell run={run} test={test} />
        </TableCell>
        <TableCell sx={{ whiteSpace: "nowrap" }}>
          <StatusBadge status={run.status} label={run.status} />
        </TableCell>
        <TableCell
          sx={{ width: 44, pr: 1.5 }}
          onClick={(e) => e.stopPropagation()}
        >
          <IconButton
            size="small"
            aria-label={`Actions for ${run.name}`}
            onClick={(e) => setMenuFor({ row: r, anchorEl: e.currentTarget })}
            sx={{ color: "text.subtitle" }}
          >
            <Iconify icon="solar:menu-dots-bold" width={16} />
          </IconButton>
        </TableCell>
      </TableRow>
    );
  };

  const statusCount = (s) => allRows.filter((r) => r.run.status === s).length;

  return (
    <Box
      sx={{ p: 2, display: "flex", flexDirection: "column", minHeight: "100%" }}
    >
      <PageHeader
        sx={{ mb: 0 }}
        title="RL training"
        description="Every training run across your environments."
      />

      {!envs.length ? (
        // Dev's frame: the skeleton's height, right under the header.
        <Box sx={{ height: 340, display: "grid" }}>
          <NoEnvironments
            onBuild={() =>
              navigate(`${paths.dashboard.simulate.environments}?tab=build`)
            }
          />
        </Box>
      ) : (
        <>
          <ListToolbar flexWrap="wrap" rowGap={1}>
            <TextField
              size="small"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setPage(0);
              }}
              placeholder="Search by run or environment"
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon="solar:magnifer-linear"
                      width={16}
                      sx={{ color: "text.subtitle" }}
                    />
                  </InputAdornment>
                ),
              }}
              sx={{ width: 260, ...compactInputSx }}
            />
            <FilterSelect
              label="Environment"
              value={filters.env}
              onChange={setFilter("env")}
              options={[
                {
                  value: "all",
                  label: "All environments",
                  count: allRows.length,
                },
                ...perEnv
                  .filter((g) => g.runs.length)
                  .map((g) => ({
                    value: g.env.id,
                    label: g.env.name,
                    count: g.runs.length,
                  })),
              ]}
            />
            <FilterSelect
              label="Status"
              value={filters.status}
              onChange={setFilter("status")}
              options={[
                { value: "all", label: "All statuses", count: allRows.length },
                ...STATUS_CHOICES.filter(
                  (s) => statusCount(s) || filters.status === s,
                ).map((s) => ({ value: s, label: s, count: statusCount(s) })),
              ]}
            />
            <FilterSelect
              label="Trains"
              value={filters.trains}
              onChange={setFilter("trains")}
              options={[
                { value: "all", label: "Models and agents" },
                ...TRAINS_CHOICES.map((t) => ({ value: t, label: t })),
              ]}
            />
            <FilterSelect
              label="Started"
              value={filters.started}
              onChange={setFilter("started")}
              options={[
                { value: "all", label: "Any time" },
                ...STARTED_CHOICES.map((t) => ({ value: t, label: t })),
              ]}
            />
            {filtering && (
              <Button
                variant="outlined"
                size="small"
                onClick={() => {
                  setQuery("");
                  setFilters(EMPTY_FILTERS);
                  setPage(0);
                }}
              >
                {`Clear · ${shown.length} of ${allRows.length}`}
              </Button>
            )}
          </ListToolbar>

          {selected.length > 0 && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{
                mb: 1,
                px: 2,
                py: 1,
                borderRadius: "8px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Typography sx={{ typography: "s2", flex: 1 }}>
                <Box component="span" sx={{ fontWeight: 600 }}>
                  {selected.length}
                </Box>
                <Box component="span" sx={{ color: "text.secondary" }}>
                  {selected.length === 1 ? " run selected" : " runs selected"}
                </Box>
              </Typography>
              <Button
                variant="outlined"
                size="small"
                onClick={() => setSelected([])}
              >
                Clear
              </Button>
              <Tooltip arrow title={compareWhy || ""}>
                <span>
                  <Button
                    variant="outlined"
                    size="small"
                    disabled={!!compareWhy}
                    onClick={() => compare(picked)}
                    startIcon={
                      <Iconify icon="solar:sort-horizontal-linear" width={14} />
                    }
                  >
                    Compare
                  </Button>
                </span>
              </Tooltip>
              <Tooltip
                arrow
                title={
                  deletable.length
                    ? ""
                    : "Your trainer is still sending these runs"
                }
              >
                <span>
                  <Button
                    variant="outlined"
                    size="small"
                    disabled={!deletable.length}
                    onClick={() =>
                      setConfirm({ kind: "delete", rows: deletable })
                    }
                    startIcon={
                      <Iconify icon="solar:trash-bin-trash-linear" width={14} />
                    }
                    sx={{
                      color: "status.danger.fg",
                      "&:hover": { bgcolor: "status.danger.bg" },
                    }}
                  >
                    {deletable.length && deletable.length < picked.length
                      ? `Delete ${deletable.length}`
                      : "Delete"}
                  </Button>
                </span>
              </Tooltip>
            </Stack>
          )}

          <Box sx={{ overflowX: "auto" }}>
            <Table
              size="small"
              sx={TABLE_SX}
              aria-label={`${shown.length} runs`}
            >
              <TableHead>
                <TableRow>
                  <TableCell padding="checkbox" sx={{ width: 36, pl: 1.5 }}>
                    <Checkbox
                      size="small"
                      checked={allPicked}
                      indeterminate={somePicked && !allPicked}
                      onChange={() =>
                        setSelected((ids) =>
                          allPicked
                            ? ids.filter((id) => !pageIds.includes(id))
                            : [...new Set([...ids, ...pageIds])],
                        )
                      }
                      inputProps={{
                        "aria-label": "Select all runs on this page",
                      }}
                      sx={{ p: 0.5, ...neutralCheckboxSx }}
                    />
                  </TableCell>
                  {COLUMNS.map((c) => {
                    const head = (
                      <TableCell
                        key={c.id}
                        sortDirection={
                          sort.by === c.id
                            ? sort.desc
                              ? "desc"
                              : "asc"
                            : false
                        }
                        sx={c.num ? { textAlign: "right" } : undefined}
                      >
                        {c.sort === false ? (
                          c.label
                        ) : (
                          <TableSortLabel
                            active={sort.by === c.id}
                            direction={
                              sort.by === c.id && !sort.desc ? "asc" : "desc"
                            }
                            onClick={() => sortBy(c.id)}
                          >
                            {c.label}
                          </TableSortLabel>
                        )}
                      </TableCell>
                    );
                    return c.hint ? (
                      <Tooltip key={c.id} arrow title={c.hint}>
                        {head}
                      </Tooltip>
                    ) : (
                      head
                    );
                  })}
                  <TableCell sx={{ width: 44 }} />
                </TableRow>
              </TableHead>
              <TableBody>
                {groups.map(({ env, rows }) => {
                  const open = !closed.has(env.id);
                  const total = shown.filter((r) => r.env.id === env.id).length;
                  return (
                    <Fragment key={env.id}>
                      <TableRow
                        {...clickable(() => toggle(env.id), {
                          label: `${open ? "Collapse" : "Expand"} ${env.name}`,
                          expanded: open,
                        })}
                        sx={{ cursor: "pointer", ...focusRing }}
                      >
                        <TableCell colSpan={COLS} sx={{ py: 1 }}>
                          <Stack direction="row" alignItems="center">
                            <GroupHeaderLabel
                              name={env.name}
                              count={total}
                              noun={["run", "runs"]}
                              openHint="Open its training runs"
                              onOpen={() => navigate(envPath(env.id))}
                              open={open}
                              onToggle={() => toggle(env.id)}
                            />
                            {setupLink(env)}
                          </Stack>
                        </TableCell>
                      </TableRow>
                      {open && rows.map(runRow)}
                    </Fragment>
                  );
                })}
                {idle.map(({ env, envState, overview }) => (
                  <Fragment key={env.id}>
                    <TableRow>
                      <TableCell colSpan={COLS} sx={{ py: 1 }}>
                        <Stack direction="row" alignItems="center">
                          <GroupHeaderLabel
                            name={env.name}
                            count={0}
                            noun={["run", "runs"]}
                            openHint="Open its training runs"
                            onOpen={() => navigate(envPath(env.id))}
                            open
                            onToggle={() => {}}
                          />
                          {setupLink(env)}
                        </Stack>
                      </TableCell>
                    </TableRow>
                    <TableRow
                      hover
                      {...clickable(() => openSetup(env.id), {
                        label: `Set up RL training for ${env.name}`,
                      })}
                      sx={{ cursor: "pointer", ...focusRing }}
                    >
                      <TableCell colSpan={COLS} sx={{ ...CELL_SX, pl: 6 }}>
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {`No runs yet · ${lockText(env, envState, overview)}`}
                        </Box>
                      </TableCell>
                    </TableRow>
                  </Fragment>
                ))}
                {hasRuns && !shown.length && (
                  <TableRow>
                    <TableCell colSpan={COLS} sx={{ border: 0 }}>
                      <EmptyContent
                        icon="solar:magnifer-linear"
                        title="No runs match these filters"
                        action={
                          <Button
                            size="small"
                            variant="outlined"
                            onClick={() => {
                              setQuery("");
                              setFilters(EMPTY_FILTERS);
                            }}
                            sx={{ mt: 0.5 }}
                          >
                            Clear filters
                          </Button>
                        }
                        sx={{ py: 6 }}
                      />
                    </TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          </Box>
          {shown.length > 0 && (
            <DataTablePagination
              page={at}
              pageSize={pageSize}
              total={shown.length}
              onPageChange={setPage}
              onPageSizeChange={(n) => {
                setPageSize(n);
                setPage(0);
              }}
            />
          )}
        </>
      )}

      <Menu
        anchorEl={menuFor?.anchorEl}
        open={!!menuFor}
        onClose={() => setMenuFor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 220 } } }}
      >
        {menuItems.map((it) => (
          <Tooltip
            key={it.label}
            arrow
            placement="left"
            title={it.disabled ? it.why : ""}
          >
            <Box>
              <MenuItem
                disabled={it.disabled}
                onClick={() => {
                  setMenuFor(null);
                  it.onClick();
                }}
                sx={{
                  typography: "s2",
                  ...(it.danger && { color: "status.danger.fg" }),
                }}
              >
                <ListItemIcon
                  sx={{
                    minWidth: 28,
                    ...(it.danger && { color: "status.danger.fg" }),
                  }}
                >
                  <Iconify icon={it.icon} width={16} />
                </ListItemIcon>
                <ListItemText
                  primary={it.label}
                  primaryTypographyProps={{
                    sx: {
                      typography: "s2",
                      ...(it.danger && { color: "status.danger.fg" }),
                    },
                  }}
                />
              </MenuItem>
            </Box>
          </Tooltip>
        ))}
      </Menu>

      <ConfirmDialog
        open={!!confirm}
        onClose={() => setConfirm(null)}
        title={
          !confirm
            ? ""
            : confirm.rows.length === 1
              ? `Delete ${confirm.rows[0].run.name}?`
              : `Delete ${confirm.rows.length} runs?`
        }
        content={
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Its attempts and scores go with it. The environment stays.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => {
              remove(confirm.rows);
              setConfirm(null);
            }}
          >
            Delete
          </Button>
        }
      />
    </Box>
  );
}
