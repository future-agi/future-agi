import PropTypes from "prop-types";
import { Fragment, useMemo, useState } from "react";
import { format } from "date-fns";
import {
  Box,
  IconButton,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import StatusBadge from "src/components/status-badge/StatusBadge";
import LogViewer from "../../components/logs/LogViewer";
import useLogClock from "../../components/logs/useLogClock";
import { clickable, focusRing } from "../../components/clickable";
import { runLogOf } from "../../_mock/sandboxLogs";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { benchGraderOf } from "../../_mock/rlBenchmark";
import {
  attemptLogInputsOf,
  passRulesOf,
  stepCountOf,
} from "../../_mock/rlRuns";
import RlAttemptDrawer from "./RlAttemptDrawer";
import { Dots, FoldableChartCard, PassRateChart, TextLink } from "./RlParts";
import {
  LAST_ROW_OPEN,
  RL_NUM_SX,
  RL_RESULT_COLOR,
  RL_RUNS_COPY,
  RL_RUN_VIEW_COPY,
  RL_TABLE_SX,
  RUN_CELL_SX,
  pct,
} from "./rlCopy";

const COPY = RL_RUN_VIEW_COPY;
const RESULT_OF = (a) =>
  a.status === "Cancelled"
    ? "cancelled"
    : a.reward === 1
      ? "passed"
      : a.reward === 0
        ? "failed"
        : "not_scored";
const ROWS_PER_PAGE = 25;

// Pages a list once it passes one page, as dev's tabs do.
function usePaged(rows) {
  const [page, setPage] = useState(0);
  const [size, setSize] = useState(ROWS_PER_PAGE);
  const pages = Math.max(1, Math.ceil(rows.length / size));
  const at = Math.min(page, pages - 1);
  return {
    shown: rows.slice(at * size, (at + 1) * size),
    pager:
      rows.length > ROWS_PER_PAGE ? (
        <DataTablePagination
          page={at}
          pageSize={size}
          total={rows.length}
          onPageChange={setPage}
          onPageSizeChange={(n) => {
            setSize(n);
            setPage(0);
          }}
        />
      ) : null,
    reset: () => setPage(0),
  };
}

const Empty = ({ children }) => (
  <Typography sx={{ typography: "s2", color: "text.tertiary", py: 2 }}>
    {children}
  </Typography>
);
Empty.propTypes = { children: PropTypes.node };

// The run's figures, label and figure on one line, as dev's RlMetricLine.
function MetricLine({ items }) {
  return (
    <Box
      component="dl"
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "1fr",
          sm: `repeat(${items.length}, minmax(0, 1fr))`,
        },
        m: 0,
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      {items.map((item) => (
        <Box
          key={item.label}
          sx={{
            display: "flex",
            alignItems: "baseline",
            gap: 1,
            minWidth: 0,
            px: 1.5,
            py: 1,
            "&:not(:first-of-type)": {
              borderStyle: "solid",
              borderColor: "divider",
              borderWidth: { xs: "1px 0 0", sm: "0 0 0 1px" },
            },
          }}
        >
          <Typography
            component="dt"
            noWrap
            sx={{ typography: "s1", color: "text.tertiary", flexShrink: 0 }}
          >
            {item.label}
          </Typography>
          <Typography
            component="dd"
            sx={{
              m: 0,
              typography: "subtitle1",
              fontWeight: 600,
              color: "text.primary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {item.value ?? "—"}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}
MetricLine.propTypes = { items: PropTypes.array.isRequired };

function ScenariosTab({ run }) {
  if (!run.perScenario.length) return <Empty>{COPY.scenarios.empty}</Empty>;
  return (
    <Table size="small" sx={RL_TABLE_SX}>
      <TableHead>
        <TableRow>
          <TableCell sx={RUN_CELL_SX}>Scenario</TableCell>
          <TableCell sx={RL_NUM_SX}>Passed</TableCell>
          <TableCell sx={RL_NUM_SX}>Not scored</TableCell>
          <TableCell>Last 20</TableCell>
          <TableCell sx={{ width: "40%" }}>Most common failure</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {run.perScenario.map((s) => (
          <TableRow key={s.id}>
            <TableCell sx={{ ...RUN_CELL_SX, color: "text.primary" }}>
              <Typography noWrap sx={{ typography: "s2" }}>
                {s.title}
              </Typography>
            </TableCell>
            <TableCell sx={RL_NUM_SX}>{`${s.passed}/${s.scored}`}</TableCell>
            <TableCell sx={RL_NUM_SX}>{s.total - s.scored}</TableCell>
            <TableCell>
              <Tooltip arrow title={COPY.scenarios.last20}>
                <Box component="span" sx={{ display: "inline-flex" }}>
                  <Dots values={s.last20} />
                </Box>
              </Tooltip>
            </TableCell>
            <TableCell sx={{ maxWidth: 0 }}>
              <Tooltip arrow title={s.topFailure || ""}>
                <Typography noWrap sx={{ typography: "s2" }}>
                  {s.topFailure || "—"}
                </Typography>
              </Tooltip>
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
ScenariosTab.propTypes = { run: PropTypes.object.isRequired };

function AttemptsTab({ env, run, onOpen, filter, onFilter }) {
  const rows = useMemo(
    () =>
      [...run.attempts]
        .filter((a) => filter === "all" || RESULT_OF(a) === filter)
        .sort((a, b) => b.n - a.n),
    [run, filter],
  );
  const { shown, pager, reset } = usePaged(rows);
  const results = COPY.attempts.results;
  return (
    <Stack spacing={1.5}>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        <SegmentedTabs
          value={filter}
          onChange={(_, v) => {
            onFilter(v);
            reset();
          }}
        >
          {COPY.attempts.filters.map((r) => (
            <Tab key={r.id} value={r.id} label={r.label} />
          ))}
        </SegmentedTabs>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {COPY.attempts.count(rows.length)}
        </Typography>
      </Stack>
      {rows.length ? (
        <Box>
          <Table
            size="small"
            sx={{ ...RL_TABLE_SX, ...(pager && LAST_ROW_OPEN) }}
          >
            <TableHead>
              <TableRow>
                <TableCell sx={{ width: 56 }}>#</TableCell>
                {!run.untagged && <TableCell sx={RL_NUM_SX}>Round</TableCell>}
                <TableCell sx={RUN_CELL_SX}>Scenario</TableCell>
                <TableCell>Result</TableCell>
                <TableCell>Status</TableCell>
                <TableCell sx={RL_NUM_SX}>Steps</TableCell>
                <TableCell sx={RL_NUM_SX}>Credits</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {shown.map((a) => {
                const result = RESULT_OF(a);
                return (
                  <TableRow
                    key={a.id}
                    hover
                    {...clickable(() => onOpen(a), {
                      label: COPY.attempts.open(a.title),
                    })}
                    sx={{ cursor: "pointer", ...focusRing }}
                  >
                    <TableCell sx={{ color: "text.tertiary" }}>{a.n}</TableCell>
                    {!run.untagged && (
                      <TableCell sx={RL_NUM_SX}>{a.round}</TableCell>
                    )}
                    <TableCell sx={{ ...RUN_CELL_SX, color: "text.primary" }}>
                      <Typography noWrap sx={{ typography: "s2" }}>
                        {a.title}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ color: RL_RESULT_COLOR[result] }}>
                      {results[result]}
                    </TableCell>
                    <TableCell>{a.status}</TableCell>
                    <TableCell sx={RL_NUM_SX}>
                      {stepCountOf(env, run, a)}
                    </TableCell>
                    <TableCell sx={RL_NUM_SX}>{a.credits}</TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
          {pager}
        </Box>
      ) : (
        <Empty>
          {run.attempts.length
            ? COPY.attempts.emptyFiltered
            : COPY.attempts.empty}
        </Empty>
      )}
    </Stack>
  );
}
AttemptsTab.propTypes = {
  env: PropTypes.object,
  run: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
  filter: PropTypes.string.isRequired,
  onFilter: PropTypes.func.isRequired,
};

/* One row per pass rule of the scenarios in this run, and how often it held. */
function RulesTab({ rules }) {
  if (!rules.length) return <Empty>{COPY.rules.empty}</Empty>;
  return (
    <Table size="small" sx={RL_TABLE_SX}>
      <TableHead>
        <TableRow>
          <TableCell sx={RUN_CELL_SX}>Pass rule</TableCell>
          <TableCell sx={RL_NUM_SX}>Passed</TableCell>
          <TableCell sx={RL_NUM_SX}>Pass rate</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {rules.map((r) => (
          <TableRow key={r.id}>
            <TableCell sx={{ ...RUN_CELL_SX, color: "text.primary" }}>
              <Stack direction="row" alignItems="center" spacing={1}>
                <Typography noWrap sx={{ typography: "s2", minWidth: 0 }}>
                  {r.text}
                </Typography>
                {COPY.rules.kinds[r.kind] && (
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.tertiary",
                      flexShrink: 0,
                    }}
                  >
                    {COPY.rules.kinds[r.kind]}
                  </Typography>
                )}
              </Stack>
            </TableCell>
            <TableCell sx={RL_NUM_SX}>{`${r.passed}/${r.checked}`}</TableCell>
            <TableCell sx={{ ...RL_NUM_SX, color: "text.primary" }}>
              {pct(r.rate)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
RulesTab.propTypes = { rules: PropTypes.array.isRequired };

// When an attempt finished: the run's start, a minute an attempt (mock).
const finishedOf = (run, a) =>
  run.startedAt ? Date.parse(run.startedAt) + a.n * 60000 : null;

function AttemptLog({ env, run, attempt }) {
  const now = useLogClock(false, 2000);
  const log = useMemo(() => {
    const { run: r, tasks } = attemptLogInputsOf(run, attempt, env);
    return runLogOf({ run: r, agent: null, tasks, tools: env?.tools, now });
  }, [run, attempt, env, now]);
  return <LogViewer log={log} maxHeight={360} />;
}
AttemptLog.propTypes = {
  env: PropTypes.object,
  run: PropTypes.object.isRequired,
  attempt: PropTypes.object.isRequired,
};

/* Each attempt's log, newest first; a row opens its log in place. */
function LogsTab({ env, run }) {
  const rows = useMemo(
    () => [...run.attempts].sort((a, b) => b.n - a.n),
    [run],
  );
  const { shown, pager } = usePaged(rows);
  const [open, setOpen] = useState(null);
  if (!rows.length) return <Empty>{COPY.logs.empty}</Empty>;
  const results = COPY.attempts.results;
  return (
    <Box>
      <Table size="small" sx={{ ...RL_TABLE_SX, ...(pager && LAST_ROW_OPEN) }}>
        <TableHead>
          <TableRow>
            <TableCell sx={{ width: 32 }} />
            <TableCell sx={RUN_CELL_SX}>Scenario</TableCell>
            <TableCell>Result</TableCell>
            <TableCell sx={RL_NUM_SX}>Errors</TableCell>
            <TableCell>Finished</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {shown.map((a) => {
            const result = RESULT_OF(a);
            const isOpen = open === a.id;
            const finished = finishedOf(run, a);
            return (
              <Fragment key={a.id}>
                <TableRow
                  hover
                  {...clickable(() => setOpen(isOpen ? null : a.id), {
                    label: COPY.logs.open(a.title),
                  })}
                  aria-expanded={isOpen}
                  sx={{ cursor: "pointer", ...focusRing }}
                >
                  <TableCell>
                    <Iconify
                      icon="solar:alt-arrow-right-linear"
                      width={14}
                      sx={{
                        display: "block",
                        color: "text.tertiary",
                        transform: isOpen ? "rotate(90deg)" : "none",
                      }}
                    />
                  </TableCell>
                  <TableCell sx={{ ...RUN_CELL_SX, color: "text.primary" }}>
                    <Typography noWrap sx={{ typography: "s2" }}>
                      {a.title}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ color: RL_RESULT_COLOR[result] }}>
                    {results[result]}
                  </TableCell>
                  <TableCell sx={RL_NUM_SX}>
                    {a.status === "Complete" || a.status === "Cancelled"
                      ? 0
                      : 1}
                  </TableCell>
                  <TableCell>
                    {finished ? format(finished, "MMM d, HH:mm") : "—"}
                  </TableCell>
                </TableRow>
                {isOpen && (
                  <TableRow>
                    <TableCell
                      colSpan={5}
                      sx={{ "&&": { height: "auto", py: 1 } }}
                    >
                      <AttemptLog env={env} run={run} attempt={a} />
                    </TableCell>
                  </TableRow>
                )}
              </Fragment>
            );
          })}
        </TableBody>
      </Table>
      {pager}
    </Box>
  );
}
LogsTab.propTypes = {
  env: PropTypes.object,
  run: PropTypes.object.isRequired,
};

/* One training run: its numbers, its pass rate over time, then scenarios,
   attempts and logs. The way back is the breadcrumb. */
export default function RlRunView({ env, envState, run, onBack }) {
  const [tab, setTab] = useState("scenarios");
  const bench = benchGraderOf(env);
  const [attempt, setAttempt] = useState(null);
  const [filter, setFilter] = useState("all");
  const rules = useMemo(
    () => passRulesOf(env, envState, run, null),
    [env, envState, run],
  );
  const version = envLabelOf(env, envState, envState.lockedRelease.version);
  const name = run.untagged ? RL_RUNS_COPY.untagged : run.name;
  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
        <TextLink onClick={onBack} sx={{ typography: "s2", fontWeight: 400 }}>
          {COPY.crumb}
        </TextLink>
        {" / "}
        <Box component="span" sx={{ color: "text.primary" }}>
          {name}
        </Box>
      </Typography>

      <Stack direction="row" alignItems="center" spacing={1.5}>
        <IconButton
          size="small"
          onClick={onBack}
          aria-label={COPY.back}
          sx={{ flexShrink: 0 }}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={20} />
        </IconButton>
        <Box flex={1} minWidth={0}>
          <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
            {name}
          </Typography>
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {`${COPY.subtitle(env.name, version, RL_RUNS_COPY.kinds[run.way])} ·`}
            </Typography>
            <StatusBadge status={run.status} label={run.status} />
          </Stack>
        </Box>
      </Stack>

      <MetricLine
        items={[
          { label: COPY.metrics.passRate, value: pct(run.passRate) },
          {
            label: COPY.metrics.attempts,
            value: run.attemptCount.toLocaleString(),
          },
          {
            label: COPY.metrics.notScored,
            value: run.notScored.toLocaleString(),
          },
          { label: COPY.metrics.credits, value: run.credits.toLocaleString() },
        ]}
      />

      {/* No rounds, no curve: untagged attempts have none. */}
      {!run.untagged && run.series?.length > 0 && (
        <FoldableChartCard title={COPY.chart.title}>
          <Box sx={{ p: 1.5 }}>
            <PassRateChart
              lines={[{ name: run.name, series: run.series }]}
              rounds={run.rounds.at(-1)?.round || 0}
            />
          </Box>
        </FoldableChartCard>
      )}

      <Box>
        <CustomTabs value={tab} onChange={(_, v) => setTab(v)} sx={{ mb: 1.5 }}>
          <Tab value="scenarios" label={COPY.tabs.scenarios} />
          {/* A benchmark's own grader decides; it has no pass rules of ours. */}
          {!bench && <Tab value="rules" label={COPY.tabs.rules} />}
          <Tab value="attempts" label={COPY.tabs.attempts} />
          <Tab value="logs" label={COPY.tabs.logs} />
        </CustomTabs>
        {tab === "scenarios" && <ScenariosTab run={run} />}
        {tab === "rules" && <RulesTab rules={rules} />}
        {tab === "attempts" && (
          <AttemptsTab
            env={env}
            run={run}
            onOpen={setAttempt}
            filter={filter}
            onFilter={setFilter}
          />
        )}
        {tab === "logs" && <LogsTab env={env} run={run} />}
      </Box>

      <RlAttemptDrawer
        env={env}
        envState={envState}
        run={run}
        attempt={attempt}
        onClose={() => setAttempt(null)}
      />
    </Stack>
  );
}
RlRunView.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  /* Kept for callers; the run view reads one run. */
  runs: PropTypes.array,
  onBack: PropTypes.func.isRequired,
};
