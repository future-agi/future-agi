import PropTypes from "prop-types";
import { benchGraderOf } from "../../_mock/rlBenchmark";
import { useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TableSortLabel,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import StatusBadge from "src/components/status-badge/StatusBadge";
import LogViewer from "../../components/logs/LogViewer";
import useLogClock from "../../components/logs/useLogClock";
import { clickable, focusRing } from "../../components/clickable";
import { runLogOf } from "../../_mock/sandboxLogs";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  RL_WAYS,
  deltaPts,
  logInputsOf,
  comparableRunsOf,
  notScoredHotspotOf,
  passRulesOf,
  previousRunOf,
  rewardTextOf,
  stepCountOf,
  testResultsOf,
  variantOfScenarioId,
} from "../../_mock/rlRuns";
import RlAttemptDrawer from "./RlAttemptDrawer";
import { Dots, FoldableChartCard, PassRateChart, TextLink } from "./RlParts";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  deltaColor,
  pctText,
  ptsText,
} from "./rlFormat";

const PAGE = 100;
const RESULTS = [
  { id: "all", label: "All" },
  { id: "passed", label: "Passed" },
  { id: "failed", label: "Failed" },
  { id: "unscored", label: "Not scored" },
];
const resultOf = (a) =>
  a.reward === 1 ? "Passed" : a.reward === 0 ? "Failed" : "Not scored";

function ScenariosTab({ run }) {
  return (
    <Table size="small" sx={TABLE_SX}>
      <TableHead>
        <TableRow>
          <TableCell>Scenario</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Passed</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Not scored</TableCell>
          <TableCell>Last 20</TableCell>
          <TableCell>Most common failure</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {run.perScenario.map((s) => (
          <TableRow key={s.id}>
            <TableCell
              sx={{ typography: "s2", color: "text.primary", maxWidth: 360 }}
            >
              <Typography noWrap sx={{ typography: "s2" }}>
                {s.title}
                {/* The variant tells apart scenarios that share a title. */}
                {variantOfScenarioId(s.id) && (
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    {` · ${variantOfScenarioId(s.id)}`}
                  </Box>
                )}
              </Typography>
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              {`${s.passed}/${s.scored}`}
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              {s.total - s.scored}
            </TableCell>
            <TableCell>
              <Dots values={s.last20} />
            </TableCell>
            <TableCell sx={CELL_SX}>{s.topFailure || "—"}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
ScenariosTab.propTypes = { run: PropTypes.object.isRequired };

function AttemptsTab({ env, run, onOpen, filter, rule, onFilter, onRule }) {
  const [sort, setSort] = useState({ by: "n", dir: "desc" });
  const [shown, setShown] = useState(PAGE);
  const rows = useMemo(() => {
    const list = run.attempts
      .filter((a) =>
        filter === "failed"
          ? a.reward === 0
          : filter === "passed"
            ? a.reward === 1
            : filter === "unscored"
              ? a.reward == null
              : true,
      )
      .filter((a) => !rule || (a.reward === 0 && a.ruleId === rule.id));
    const val = {
      n: (a) => a.n,
      scenario: (a) => a.title,
      result: (a) => resultOf(a),
    }[sort.by];
    const dir = sort.dir === "asc" ? 1 : -1;
    return [...list].sort((a, b) => {
      const x = val(a);
      const y = val(b);
      return (x < y ? -1 : x > y ? 1 : 0) * dir;
    });
  }, [run, filter, rule, sort]);
  const head = (by, label, sx) => (
    <TableCell sx={sx} sortDirection={sort.by === by ? sort.dir : false}>
      <TableSortLabel
        active={sort.by === by}
        direction={sort.by === by ? sort.dir : "asc"}
        onClick={() =>
          setSort((s) => ({
            by,
            dir: s.by === by && s.dir === "asc" ? "desc" : "asc",
          }))
        }
      >
        {label}
      </TableSortLabel>
    </TableCell>
  );
  return (
    <Stack spacing={1.5}>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        <SegmentedTabs
          value={filter}
          onChange={(_, v) => {
            onFilter(v);
            setShown(PAGE);
          }}
        >
          {RESULTS.map((r) => (
            <Tab key={r.id} value={r.id} label={r.label} />
          ))}
        </SegmentedTabs>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {`${rows.length.toLocaleString()} attempts`}
        </Typography>
        {rule && (
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.secondary", maxWidth: 360 }}
            >
              {`Failed rule: ${rule.text}`}
            </Typography>
            <IconButton
              size="small"
              onClick={onRule}
              aria-label="Clear rule filter"
              sx={{ p: 0.25 }}
            >
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </Stack>
        )}
      </Stack>
      <Table size="small" sx={TABLE_SX}>
        <TableHead>
          <TableRow>
            {head("n", "#", { width: 56 })}
            {run.untagged ? null : (
              <TableCell sx={{ textAlign: "right" }}>Round</TableCell>
            )}
            {head("scenario", "Scenario")}
            {head("result", "Result")}
            <TableCell>Status</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Steps</TableCell>
            <TableCell sx={{ textAlign: "right" }}>Credits</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.slice(0, shown).map((a) => (
            <TableRow
              key={a.id}
              hover
              {...clickable(() => onOpen(a), { label: `Open attempt ${a.n}` })}
              sx={{ cursor: "pointer", ...focusRing }}
            >
              <TableCell
                sx={{
                  ...NUM_SX,
                  textAlign: "left",
                  color: "text.tertiary",
                }}
              >
                {a.n}
              </TableCell>
              {run.untagged ? null : (
                <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                  {a.round}
                </TableCell>
              )}
              <TableCell sx={{ typography: "s2", maxWidth: 320 }}>
                <Typography noWrap sx={{ typography: "s2" }}>
                  {a.title}
                  {variantOfScenarioId(a.scenarioId) && (
                    <Box component="span" sx={{ color: "text.tertiary" }}>
                      {` · ${variantOfScenarioId(a.scenarioId)}`}
                    </Box>
                  )}
                </Typography>
              </TableCell>
              <TableCell
                sx={{
                  ...CELL_SX,
                  color:
                    a.reward === 0
                      ? "status.danger.fg"
                      : a.reward == null
                        ? "text.tertiary"
                        : "text.secondary",
                }}
              >
                {a.reward == null ? rewardTextOf(a.reward) : resultOf(a)}
              </TableCell>
              <TableCell sx={CELL_SX}>{a.status}</TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {stepCountOf(env, run, a)}
              </TableCell>
              <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                {a.credits}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {rows.length > shown && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            onClick={() => setShown((n) => n + PAGE)}
            sx={{ color: "text.primary", borderColor: "divider" }}
          >
            {`Show ${Math.min(PAGE, rows.length - shown)} more`}
          </Button>
        </Box>
      )}
    </Stack>
  );
}
AttemptsTab.propTypes = {
  env: PropTypes.object,
  run: PropTypes.object.isRequired,
  onOpen: PropTypes.func.isRequired,
  filter: PropTypes.string.isRequired,
  rule: PropTypes.object,
  onFilter: PropTypes.func.isRequired,
  onRule: PropTypes.func.isRequired,
};

/* One row per pass rule (sub-goal) of the scenarios in this run: how often
   it held, and the change against the previous run of the same way in.
   A row opens the attempts where that rule failed. */
function RulesTab({ rules, prev, onOpen }) {
  if (!rules.length)
    return (
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        No scored attempts yet.
      </Typography>
    );
  return (
    <Table size="small" sx={TABLE_SX}>
      <TableHead>
        <TableRow>
          <TableCell>Pass rule</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Passed</TableCell>
          <TableCell sx={{ textAlign: "right" }}>Pass rate</TableCell>
          <TableCell sx={{ textAlign: "right" }}>
            {prev ? "Change" : ""}
          </TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {rules.map((r) => (
          <TableRow
            key={r.id}
            hover
            {...clickable(() => onOpen(r), {
              label: `Open attempts that failed: ${r.text}`,
            })}
            sx={{ cursor: "pointer", ...focusRing }}
          >
            <TableCell sx={{ typography: "s2", maxWidth: 480 }}>
              <Typography noWrap sx={{ typography: "s2" }}>
                {r.text}
              </Typography>
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
              {`${r.passed}/${r.checked}`}
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: "text.primary" }}>
              {pctText(r.rate)}
            </TableCell>
            <TableCell sx={{ ...NUM_SX, color: deltaColor(r.delta) }}>
              {ptsText(r.delta) || "—"}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
RulesTab.propTypes = {
  rules: PropTypes.array.isRequired,
  prev: PropTypes.object,
  onOpen: PropTypes.func.isRequired,
};

function LogsTab({ env, run }) {
  const live = run.status === "Running";
  const now = useLogClock(live, 2000);
  const log = useMemo(() => {
    const { run: r, tasks } = logInputsOf(run, env);
    return runLogOf({ run: r, agent: null, tasks, now });
  }, [run, env, now]);
  return <LogViewer log={log} maxHeight={560} />;
}
LogsTab.propTypes = {
  env: PropTypes.object,
  run: PropTypes.object.isRequired,
};

/* One training run: its numbers, its pass rate over time, then scenarios,
   attempts and logs. The way back is the breadcrumb. */
export default function RlRunView({
  env,
  envState,
  run,
  runs,
  onBack,
  onCompare,
}) {
  const [tab, setTab] = useState("scenarios");
  const bench = benchGraderOf(env);
  const [attempt, setAttempt] = useState(null);
  /* Attempts filtered by result, and by the pass rule that failed. */
  const [filter, setFilter] = useState("all");
  const [rule, setRule] = useState(null);
  const prev = run.untagged ? null : previousRunOf(runs, run);
  const rules = useMemo(
    () => passRulesOf(env, envState, run, prev),
    [env, envState, run, prev],
  );
  const hotspot = notScoredHotspotOf(run);
  const shortcut = run.untagged
    ? false
    : !!testResultsOf(env, envState, runs).find((t) => t.run.id === run.id)
        ?.shortcut;
  const openAttempts = (result, r = null) => {
    setFilter(result);
    setRule(r);
    setTab("attempts");
  };
  /* Compare with the earlier run of the same way in, else any other run of it. */
  const other = run.untagged
    ? null
    : prev || comparableRunsOf(runs, run)[0] || null;
  const delta = deltaPts(run.passRate, prev?.passRate);
  const version = envLabelOf(env, envState, envState.lockedRelease.version);
  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
        <TextLink onClick={onBack} sx={{ typography: "s2", fontWeight: 400 }}>
          Training runs
        </TextLink>
        {" / "}
        <Box component="span" sx={{ color: "text.primary" }}>
          {run.name}
        </Box>
      </Typography>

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
        <Box flex={1} minWidth={0}>
          <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
            {run.name}
          </Typography>
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {`${env.name} ${version} · train · ${RL_WAYS[run.way] || "No run name"} ·`}
            </Typography>
            <StatusBadge status={run.status} label={run.status} />
          </Stack>
        </Box>
        {/* Only a run of the same way in is a fair comparison. */}
        <Tooltip
          arrow
          title={
            other
              ? ""
              : run.untagged
                ? "Add a run name to compare"
                : "No other run from the same way in"
          }
        >
          <span>
            <Button
              size="small"
              variant="outlined"
              disabled={!other}
              onClick={() => onCompare(run.id, other.id)}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Compare
            </Button>
          </span>
        </Tooltip>
      </Stack>

      {shortcut && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            px: 1.5,
            minHeight: 40,
          }}
        >
          <Iconify
            icon="solar:danger-triangle-linear"
            width={14}
            sx={{ color: "status.warning.fg", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
            {
              "Practice rose but test didn't. The model may have found a shortcut. "
            }
            <TextLink
              onClick={() => openAttempts("passed")}
              sx={{ typography: "s2" }}
            >
              Read a few passing attempts.
            </TextLink>
          </Typography>
        </Stack>
      )}

      {hotspot && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            px: 1.5,
            minHeight: 40,
          }}
        >
          <Iconify
            icon="solar:danger-triangle-linear"
            width={14}
            sx={{ color: "status.warning.fg", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
            {`${hotspot.notScored} of ${hotspot.of} Not scored came from one task, "${hotspot.title}${variantOfScenarioId(hotspot.id) ? ` · ${variantOfScenarioId(hotspot.id)}` : ""}". Its grader or scenario needs a look, not the model. `}
            <TextLink
              onClick={() => openAttempts("unscored")}
              sx={{ typography: "s2" }}
            >
              Open Not scored attempts.
            </TextLink>
          </Typography>
        </Stack>
      )}

      <MetricStrip
        dense
        items={[
          {
            label: "Pass rate",
            value: pctText(run.passRate),
            tooltip: prev
              ? `${run.passed} of ${run.scored} scored attempts passed · change vs ${prev.name}`
              : `${run.passed} of ${run.scored} scored attempts passed`,
            change: ptsText(delta) || null,
            trend: delta > 0 ? "better" : delta < 0 ? "worse" : "flat",
          },
          { label: "Attempts", value: run.attemptCount.toLocaleString() },
          { label: "Not scored", value: String(run.notScored) },
          { label: "Credits", value: run.credits.toLocaleString() },
        ]}
      />

      <FoldableChartCard title="Pass rate by round">
        <Box sx={{ p: 1.5 }}>
          {run.untagged ? (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              Add run and round to see a curve
            </Typography>
          ) : (
            <PassRateChart
              lines={[
                { name: run.name, series: run.series },
                ...(prev
                  ? [{ name: prev.name, series: prev.series, dashed: true }]
                  : []),
              ]}
              rounds={Math.max(
                run.rounds.at(-1)?.round || 0,
                prev?.rounds.at(-1)?.round || 0,
              )}
            />
          )}
        </Box>
      </FoldableChartCard>

      <Box>
        <CustomTabs value={tab} onChange={(_, v) => setTab(v)} sx={{ mb: 1.5 }}>
          <Tab value="scenarios" label="Scenarios" />
          {/* A benchmark's own grader decides; it has no pass rules of ours. */}
          {!bench && <Tab value="rules" label="Pass rules" />}
          <Tab value="attempts" label="Attempts" />
          <Tab value="logs" label="Logs" />
        </CustomTabs>
        {tab === "scenarios" && <ScenariosTab run={run} />}
        {tab === "rules" && (
          <RulesTab
            rules={rules}
            prev={prev}
            onOpen={(r) => openAttempts("all", r)}
          />
        )}
        {tab === "attempts" && (
          <AttemptsTab
            env={env}
            run={run}
            onOpen={setAttempt}
            filter={filter}
            rule={rule}
            onFilter={setFilter}
            onRule={() => setRule(null)}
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
  runs: PropTypes.array.isRequired,
  onBack: PropTypes.func.isRequired,
  onCompare: PropTypes.func.isRequired,
};
