import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  ButtonBase,
  Link,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";

import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import AttemptView, { GradeBadge } from "../components/AttemptView";
import RewardChart from "../components/RewardChart";
import StageFrame, { Panel } from "../components/StageFrame";
import { matchesFilters, useAttempts, useRlAccess, useTrainingRuns, type AttemptFilters } from "../rlApi";
import { runFinished, runPct, shortId, type RlCtx } from "../rlContext";
import { NO_GRADE_LABEL, NOT_SCORED_REASON } from "../rlGrading";
import { passRates, rewardHealth } from "../rlHealth";
import type { NotScoredCode, RlAttempt } from "../rlTypes";
import { HandoffBanner } from "./TrainStage";

const COPY = Object.freeze({
  title: "Results",
  run: "Training run",
  allAttempts: "All attempts (no run name)",
  noRunName: "No curve yet. A learning curve needs each attempt's run name and round, which your trainer adds in one line.",
  noRunNameLink: "Show the line (step 7)",
  curve: "Share of attempts that pass, by round",
  health: "Health checks",
  byRule: "Pass rate by pass rule",
  byRuleHint: "Click a rule to filter the attempts below.",
  attempts: "Attempts",
  tries: "Tries, baselines and exams",
  triesBody: "This environment's real runs that came from this tab or ran on a split. They live in the Runs tab.",
  noRuns: "No tries, baselines or exams yet.",
  empty: "No attempts yet. Your trainer's attempts appear here on their own.",
  goTrain: "Go to step 6",
  preview: "Preview: play a sample first attempt",
  openRuns: "Open Runs",
  free: "Free",
  allTasks: "All tasks",
  allRules: "All pass rules",
  allReasons: "All reasons",
});

const num = new Intl.NumberFormat("en-US");
const pct = (n: number | null | undefined) => (n == null ? "-" : `${Math.round(n * 100)}%`);
const ago = (m: number) => (m < 1 ? "Just now" : m < 60 ? `${m} min ago` : `${Math.round(m / 60)} h ago`);

function gradeCell(a: RlAttempt) {
  if (a.status) return <GradeBadge reward={null} status={a.status} size="sm" />;
  if (a.reward == null)
    return (
      <Stack spacing={0.25}>
        <GradeBadge reward={null} size="sm" />
        <Typography sx={{ typography: "s3", color: "text.secondary" }} data-testid="rl-attempt-reason">
          {a.notScored ? NOT_SCORED_REASON[a.notScored] : ""}
        </Typography>
      </Stack>
    );
  return <GradeBadge reward={a.reward} size="sm" />;
}

export default function ResultsStage({ ctx }: { ctx: RlCtx }) {
  const navigate = useNavigate();
  const runs = useTrainingRuns(ctx.env.id);
  const access = useRlAccess(ctx.dataEnv, ctx.sets);
  const [runId, setRunId] = useState<string>("");
  const [filters, setFilters] = useState<AttemptFilters>({ grade: "all", task: "", rule: "", reason: "" });
  const [openId, setOpenId] = useState<string | null>(null);
  const all = useAttempts(ctx.dataEnv, ctx.sets).data;
  const shown = useMemo(() => all.filter((a) => matchesFilters(a, filters)), [all, filters]);
  const open = all.find((a) => a.id === openId) ?? null;
  const run = runs.data.find((r) => r.id === runId) ?? runs.data[0] ?? null;
  const curve = (run?.passByRound ?? []).filter((v): v is number => v != null);
  const last = curve[curve.length - 1] ?? null;
  const first = curve[0] ?? null;
  const checks = rewardHealth(all, run);
  const rates = passRates(all);
  const tasks = [...new Map(all.map((a) => [a.taskKey ?? a.task, a.task])).entries()];
  const realRuns = ctx.runs.filter(
    (r) => r.split || (ctx.journey.lastTry?.scenarioKey && r.scenarioIds.includes(ctx.journey.lastTry.scenarioKey) && r.scenarioIds.length === 1),
  );
  const openRun = (executionId: string) =>
    ctx.env.platform?.runTestId && navigate(paths.dashboard.simulate.environments.execution(ctx.env.id, ctx.env.platform.runTestId, executionId));

  const triesTable = (
    <Panel title={COPY.tries} testId="rl-results-runs">
      <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1 }}>{COPY.triesBody}</Typography>
      {realRuns.length ? (
        <Table size="small" aria-label={COPY.tries}>
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell>Run</TableCell>
              <TableCell>Kind</TableCell>
              <TableCell align="right">Passed</TableCell>
              <TableCell>State</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {realRuns.map((r) => (
              <TableRow key={r.executionId} hover onClick={() => openRun(r.executionId)} sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }}>
                <TableCell>{r.label ?? `Run ${shortId(r.executionId)}`}</TableCell>
                <TableCell>{r.split === "test" ? "Exam (test split)" : r.split === "train" ? "Practice (train split)" : "Try"}</TableCell>
                <TableCell align="right">{runPct(r)}</TableCell>
                <TableCell>{runFinished(r) ? "Finished" : r.runState ?? "-"}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      ) : (
        <Typography sx={{ typography: "s1", color: "text.tertiary" }}>{COPY.noRuns}</Typography>
      )}
    </Panel>
  );

  if (!all.length) {
    return (
      <StageFrame stage="results" title={COPY.title} cli={ctx.cli} onNext={ctx.go} onTroubleshoot={ctx.troubleshoot}>
        <HandoffBanner zone="back" />
        <EmptyState
          variant="no-results"
          icon="solar:chart-2-linear"
          title={COPY.empty}
          action={
            <Button size="small" variant="outlined" color="inherit" onClick={() => ctx.go("train")}>
              {COPY.goTrain}
            </Button>
          }
          secondaryAction={
            <Stack direction="row" spacing={1} alignItems="center">
              <Button size="small" variant="text" onClick={access.playSample}>
                {COPY.preview}
              </Button>
            </Stack>
          }
        />
        {triesTable}
      </StageFrame>
    );
  }

  return (
    <StageFrame stage="results" title={COPY.title} cli={ctx.cli} onNext={ctx.go} onTroubleshoot={ctx.troubleshoot}>
      <HandoffBanner zone="back" />
      {runs.data.length > 0 && (
        <>
          <Stack direction="row" spacing={1.5} alignItems="center">
            <TextField select size="small" label={COPY.run} value={run?.id ?? ""} onChange={(e) => setRunId(e.target.value)} sx={{ minWidth: 260 }}>
              {runs.data.map((r) => (
                <MenuItem key={r.id} value={r.id}>
                  {r.name} · started {r.startedDaysAgo === 1 ? "yesterday" : `${r.startedDaysAgo} days ago`}
                </MenuItem>
              ))}
            </TextField>
            {run && <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{run.trainer}</Typography>}
          </Stack>
          {run && (
            <MetricStrip
              wrap
              items={[
                {
                  label: "Share passing, latest round",
                  value: pct(last),
                  change: first != null && last != null ? `${last >= first ? "+" : ""}${Math.round((last - first) * 100)} pts since round 1` : undefined,
                  trend: first != null && last != null ? (last > first ? "better" : last < first ? "worse" : "flat") : undefined,
                },
                { label: "Rounds", value: num.format(run.passByRound.length) },
                { label: "Attempts", value: num.format(run.attempts) },
                { label: "Not scored", value: num.format(run.notScored), hint: "Left out" },
                { label: "Credits used", value: num.format(Math.round(run.credits)) },
              ]}
            />
          )}
        </>
      )}

      <Box sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", lg: "1.6fr 1fr" }, alignItems: "start" }}>
        <Panel title={COPY.curve}>
          {run ? (
            <RewardChart runs={[run]} />
          ) : (
            <Stack spacing={0.5} alignItems="flex-start" data-testid="rl-no-curve">
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.noRunName}</Typography>
              <Link component="button" type="button" underline="hover" onClick={() => ctx.go("report")} sx={{ typography: "s1" }}>
                {COPY.noRunNameLink}
              </Link>
            </Stack>
          )}
        </Panel>
        <Panel title={COPY.health}>
          <Stack spacing={1.25} data-testid="rl-health">
            {checks.map((c) => (
              <Stack key={c.id} direction="row" spacing={1} alignItems="flex-start">
                <Iconify
                  icon={c.role === "success" ? "solar:check-circle-bold" : c.role === "danger" ? "solar:danger-triangle-bold" : "solar:info-circle-bold"}
                  width={16}
                  sx={{ color: `status.${c.role}.fg`, mt: "1px", flexShrink: 0 }}
                />
                <Box sx={{ minWidth: 0 }}>
                  <Typography sx={{ typography: "s1", fontWeight: 500 }}>{c.title}</Typography>
                  <Typography sx={{ typography: "s3", color: "text.secondary" }}>{c.body}</Typography>
                  {c.taskKey && (
                    <Button size="small" variant="text" sx={{ px: 0 }} onClick={() => setFilters({ ...filters, task: c.taskKey ?? "" })}>
                      Open task
                    </Button>
                  )}
                </Box>
              </Stack>
            ))}
          </Stack>
        </Panel>
      </Box>

      <Panel title={COPY.byRule}>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 1 }}>{COPY.byRuleHint}</Typography>
        <Stack spacing={0.5}>
          {rates.map((r) => (
            <ButtonBase
              key={r.id}
              onClick={() => setFilters({ ...filters, rule: filters.rule === r.id ? "" : r.id })}
              sx={{
                display: "grid",
                gridTemplateColumns: { xs: "1fr 48px", md: "minmax(0, 320px) 1fr 48px" },
                gap: 1.5,
                alignItems: "center",
                py: 0.5,
                px: 0.75,
                borderRadius: "4px",
                bgcolor: filters.rule === r.id ? "action.selected" : "transparent",
                textAlign: "left",
              }}
            >
              <Typography noWrap sx={{ typography: "s1" }}>
                {r.name}
              </Typography>
              <Box sx={{ display: { xs: "none", md: "block" }, height: 6, borderRadius: "3px", bgcolor: "action.hover", overflow: "hidden" }}>
                <Box sx={{ width: pct(r.rate), height: 1, bgcolor: "text.secondary" }} />
              </Box>
              <Typography sx={{ typography: "s1", textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{pct(r.rate)}</Typography>
            </ButtonBase>
          ))}
        </Stack>
      </Panel>

      <Box>
        <Typography sx={{ typography: "m3", mb: 0.75 }}>{COPY.attempts}</Typography>
        <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", rowGap: 1, mb: 1 }}>
          <TextField
            select
            size="small"
            label="Grade"
            value={filters.grade}
            onChange={(e) => setFilters({ ...filters, grade: e.target.value as AttemptFilters["grade"] })}
            sx={{ minWidth: 150 }}
            data-testid="rl-filter-grade"
          >
            <MenuItem value="all">All grades</MenuItem>
            <MenuItem value="pass">Pass</MenuItem>
            <MenuItem value="fail">Fail</MenuItem>
            <MenuItem value="not_scored">Not scored</MenuItem>
            <MenuItem value="no_grade">No grade (cancelled, expired…)</MenuItem>
          </TextField>
          <TextField select size="small" label="Task" value={filters.task} onChange={(e) => setFilters({ ...filters, task: e.target.value })} sx={{ minWidth: 200, maxWidth: 320 }}>
            <MenuItem value="">{COPY.allTasks}</MenuItem>
            {tasks.map(([k, name]) => (
              <MenuItem key={k} value={k}>
                {name}
              </MenuItem>
            ))}
          </TextField>
          <TextField select size="small" label="Pass rule" value={filters.rule} onChange={(e) => setFilters({ ...filters, rule: e.target.value })} sx={{ minWidth: 200, maxWidth: 320 }}>
            <MenuItem value="">{COPY.allRules}</MenuItem>
            {rates.map((r) => (
              <MenuItem key={r.id} value={r.id}>
                {r.name}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            select
            size="small"
            label="Reason"
            value={filters.reason}
            onChange={(e) => setFilters({ ...filters, reason: e.target.value as NotScoredCode | "" })}
            sx={{ minWidth: 200 }}
          >
            <MenuItem value="">{COPY.allReasons}</MenuItem>
            {(Object.keys(NOT_SCORED_REASON) as NotScoredCode[]).map((k) => (
              <MenuItem key={k} value={k}>
                {NOT_SCORED_REASON[k]}
              </MenuItem>
            ))}
          </TextField>
        </Stack>
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" aria-label={COPY.attempts}>
            <TableHead>
              <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                <TableCell>Task</TableCell>
                <TableCell>Run</TableCell>
                <TableCell>Round</TableCell>
                <TableCell>Grade</TableCell>
                <TableCell>Pass rules held</TableCell>
                <TableCell align="right">Credits</TableCell>
                <TableCell align="right">When</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {shown.slice(0, 50).map((a) => {
                const task = a.rules.filter((r) => !r.worker);
                const held = task.filter((r) => r.result === "held").length;
                return (
                  <TableRow key={a.id} hover onClick={() => setOpenId(a.id)} sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }} data-testid={`rl-attempt-${a.id}`}>
                    <TableCell sx={{ maxWidth: 280 }}>
                      <Stack direction="row" spacing={0.75} alignItems="center">
                        <Typography noWrap sx={{ typography: "s1" }}>
                          {a.task}
                        </Typography>
                        {a.isTry && <StatusBadge role="neutral" variant="badge" size="sm" dot={false} label="Try" />}
                      </Stack>
                    </TableCell>
                    <TableCell>{a.run ?? "-"}</TableCell>
                    <TableCell>{a.round ?? "-"}</TableCell>
                    <TableCell>{gradeCell(a)}</TableCell>
                    <TableCell>{a.status || !task.length ? "-" : `${held}/${task.length}`}</TableCell>
                    <TableCell align="right">{a.credits ? a.credits.toFixed(2) : COPY.free}</TableCell>
                    <TableCell align="right">{ago(a.minutesAgo)}</TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
          {!shown.length && (
            <Typography sx={{ typography: "s1", color: "text.tertiary", py: 2 }}>No attempts match these filters.</Typography>
          )}
        </Box>
      </Box>

      {triesTable}

      <SideDrawer open={Boolean(open)} onClose={() => setOpenId(null)} width={680}>
        {open && (
          <Stack sx={{ height: "100%" }} data-testid="rl-attempt-drawer">
            <Box sx={{ px: 3, pt: 1.5, pb: 1.5, borderBottom: "1px solid", borderColor: "divider" }}>
              <Typography sx={{ typography: "m1", pr: 4 }}>{open.task}</Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {open.isTry ? "Try from step 2" : [open.run, open.round != null ? `round ${open.round}` : null].filter(Boolean).join(" · ")}
                {open.status ? ` · ${NO_GRADE_LABEL[open.status]}` : ""}
              </Typography>
            </Box>
            <Box sx={{ flex: 1, overflow: "auto", px: 3, py: 2 }}>
              <AttemptView attempt={open} />
            </Box>
          </Stack>
        )}
      </SideDrawer>
    </StageFrame>
  );
}
