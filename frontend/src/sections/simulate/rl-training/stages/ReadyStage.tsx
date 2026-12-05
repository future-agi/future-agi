import { useState, type ReactNode } from "react";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import { Box, Button, Link, Stack, TextField, Typography } from "@mui/material";

import CodeBlock from "src/components/code-block";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

import RefusalNotice from "../components/RefusalNotice";
import StageFrame, { Details, Panel } from "../components/StageFrame";
import { useCheckKey, useCostEstimate, useTrainerKey } from "../rlApi";
import { examPair, examPicks, runFinished, runPct, shortId, type RlCtx } from "../rlContext";
import { maskSecret } from "../rlHandoff";
import { estimateRun } from "../rlLogic";
import { RL_COPY, RL_LIMITS, RL_ROUTES } from "../rlTraining.constants";
import type { RlRunRow } from "../rlTypes";

const COPY = Object.freeze({
  title: "Get ready to train",
  route: "Way to connect",
  change: "Change",
  locked: "Exam is locked",
  lockLine: (label: string, train: number, test: number) => `Lock ${label} · ${train} practice · ${test} exam`,
  notLocked: "Not locked yet. Training without a lock is refused.",
  open: "Open",
  baseline: "Starting score on the exam",
  baselineBody: "Score your AI on the exam now, before training, so step 9 has something to compare with.",
  baselineRun: "Run the exam now",
  baselineLine: (p: string, id: string) => `Baseline: ${p} · run ${id}`,
  baselineLater: "You'll set the baseline in step 9 with your starting model's address.",
  vary: "Do grades vary?",
  varyBody: "If your AI passes every time, or fails every time, there is nothing to learn from.",
  varyRun: "Check on 3 tasks",
  varyGood: (p: number, n: number) => `${p} of ${n} passed. Good: grades vary.`,
  varyNone: (n: number) => `0 of ${n} passed. Add easier tasks first.`,
  varyAll: (n: number) => `${n} of ${n} passed. Add harder tasks first.`,
  varyNoAgent: "Checked from your trainer's first attempts in step 8, since this environment has no agent of its own to run.",
  key: "Trainer key",
  keyBody: "A trainer key can open practice tasks on this environment and nothing else. It can't read your data, open exam tasks, or change anything.",
  makeKey: "Make trainer key",
  checkKey: "Check key",
  keyWorks: (name: string) => `Works. Reaches ${name}. Checking is free.`,
  keyOnce: "Copy the secret now. It is shown only once.",
  keySample: "Sample. Trainer keys arrive with the RL release.",
  manageKeys: "Manage keys",
  keyRoles: "Anyone who can edit this environment can make a key. Workspace admins and owners can disable any key.",
  recommended: "Recommended",
  required: "Required",
  skipped: "Skipped",
  done: "Done",
  cost: "What it costs",
  estimateLine: (credits: string, balance: string) => `A typical run costs about ${credits} credits. You have ${balance}.`,
  costYours: "Your side: your GPUs and your trainer. Future AGI never runs the training.",
  costOurs:
    "Our side: credits. One charge per finished attempt, sized by how much the simulated customer wrote. Attempts that fail because of us are free. Checking a key is free.",
  costOpen: "Not decided yet: what an abandoned attempt costs. Today it costs nothing.",
  estimator: "Estimate a training run",
  tasks: "Practice tasks",
  perTask: "Attempts per task, per round",
  rounds: "Rounds",
  estimate: (a: string, c: string) => `${a} attempts · about ${c} credits`,
  balance: (b: string, cpa: number) => `Your balance: ${b} credits · ${cpa} credits per attempt`,
  over: "This run needs more credits than you have. New attempts stop when credits run out.",
  limits: "Limits",
  primary: "I'm ready. Show me the terminal steps",
  primaryWhy: "Finish lines 1, 2 and 5 first",
});

const num = new Intl.NumberFormat("en-US");

function Line({
  n,
  title,
  kind,
  state,
  children,
  action,
  testId,
}: {
  n: number;
  title: string;
  kind: "required" | "recommended";
  state: "done" | "todo" | "skipped";
  children: ReactNode;
  action?: ReactNode;
  testId: string;
}) {
  return (
    <Stack direction="row" spacing={1.5} alignItems="flex-start" sx={{ py: 1.25 }} data-testid={testId}>
      {state === "done" ? (
        <Iconify icon="solar:check-circle-bold" width={18} sx={{ color: "status.success.fg", mt: "1px", flexShrink: 0 }} />
      ) : (
        <Box
          sx={{
            width: 18,
            height: 18,
            borderRadius: "50%",
            border: "1px solid",
            borderColor: "divider",
            display: "grid",
            placeItems: "center",
            typography: "s3",
            color: "text.tertiary",
            flexShrink: 0,
          }}
        >
          {n}
        </Box>
      )}
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Stack direction="row" spacing={1} alignItems="center">
          <Typography sx={{ typography: "s1", fontWeight: 500 }}>{title}</Typography>
          <StatusBadge
            role="neutral"
            variant="badge"
            size="sm"
            dot={false}
            label={state === "skipped" ? COPY.skipped : kind === "required" ? COPY.required : COPY.recommended}
          />
        </Stack>
        <Box sx={{ typography: "s1", color: "text.secondary", mt: 0.25 }}>{children}</Box>
      </Box>
      {action && <Box sx={{ flexShrink: 0 }}>{action}</Box>}
    </Stack>
  );
}

// The newest finished "do grades vary" check: three practice keys, eight repeats.
const varyRun = (runs: RlRunRow[]) => runs.find((r) => r.scenarioIds.length === 3 && r.trials === 8 && runFinished(r)) ?? null;

export default function ReadyStage({ ctx }: { ctx: RlCtx }) {
  const navigate = useNavigate();
  const { env, locked, route, runs, scenarios, sets } = ctx;
  const key = useTrainerKey(env.id);
  const check = useCheckKey(env.id, { locked: Boolean(locked) });
  const cost = useCostEstimate(env.id);
  const practiceKeys = scenarios.filter((s) => !s.draft && sets[s.key] !== "test").map((s) => s.key);
  const [perTask, setPerTask] = useState(8);
  const [rounds, setRounds] = useState(40);
  const [tasks, setTasks] = useState<number | null>(null);
  const taskCount = tasks ?? practiceKeys.length;
  const { attempts, credits } = estimateRun(taskCount, perTask, rounds, cost.data.creditsPerAttempt);
  const hasAgent = Boolean(env.testSubject);
  const baseline = examPair(runs, locked?.id ?? null).baseline;
  const vary = varyRun(runs);

  const routeDone = Boolean(route && ctx.journey.routeConfirmed);
  const keyDone = Boolean(key.data && check.data?.ok);
  const ready = routeDone && Boolean(locked) && keyDone;

  const varyText = () => {
    if (!vary) return null;
    const n = vary.total || vary.passed + vary.failed;
    if (vary.passed === 0) return COPY.varyNone(n);
    if (vary.passed >= n) return COPY.varyAll(n);
    return COPY.varyGood(vary.passed, n);
  };

  const openRun = (r: RlRunRow) =>
    env.platform?.runTestId && navigate(paths.dashboard.simulate.environments.execution(env.id, env.platform.runTestId, r.executionId));

  const number = (label: string, value: number, set: (n: number) => void) => (
    <TextField
      size="small"
      type="number"
      label={label}
      value={value}
      onChange={(e) => set(Math.max(0, Math.floor(Number(e.target.value) || 0)))}
      inputProps={{ min: 0 }}
      sx={{ flex: 1, minWidth: 140 }}
    />
  );

  return (
    <StageFrame
      stage="ready"
      title={COPY.title}
      cli={ctx.cli}
      onTroubleshoot={ctx.troubleshoot}
      primary={
        <Stack direction="row" spacing={1} alignItems="center">
          {!ready && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }} data-testid="rl-ready-why">
              {COPY.primaryWhy}
            </Typography>
          )}
          <Button
            size="small"
            variant="contained" color="primary"
            disabled={!ready}
            onClick={() => ctx.go("train")}
            endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
            data-testid="rl-ready-primary"
          >
            {COPY.primary}
          </Button>
        </Stack>
      }
    >
      <Panel>
        <Stack divider={<Box sx={{ borderTop: "1px solid", borderColor: "divider" }} />}>
          <Line
            n={1}
            testId="rl-ready-route"
            title={COPY.route}
            kind="required"
            state={routeDone ? "done" : "todo"}
            action={
              <Button size="small" variant="text" onClick={() => ctx.go("agent")}>
                {COPY.change}
              </Button>
            }
          >
            {route ? RL_ROUTES[route].label : "Not chosen yet."}
          </Line>
          <Line
            n={2}
            testId="rl-ready-lock"
            title={COPY.locked}
            kind="required"
            state={locked ? "done" : "todo"}
            action={
              <Button size="small" variant="text" onClick={() => ctx.go("split")}>
                {COPY.open}
              </Button>
            }
          >
            {locked ? COPY.lockLine(locked.label, locked.train, locked.test) : COPY.notLocked}
          </Line>
          <Line
            n={3}
            testId="rl-ready-baseline"
            title={COPY.baseline}
            kind="recommended"
            state={baseline ? "done" : "skipped"}
            action={
              hasAgent && (
                <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("run the exam")}>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={!ctx.onStartRun || !locked || !ctx.canEdit}
                    onClick={() => ctx.onStartRun?.(undefined, 1, { initialPicks: examPicks(locked) })}
                  >
                    {COPY.baselineRun}
                  </Button>
                </ViewerLock>
              )
            }
          >
            {hasAgent ? (
              baseline ? (
                <Link component="button" type="button" underline="hover" onClick={() => openRun(baseline)} sx={{ typography: "s1" }}>
                  {COPY.baselineLine(runPct(baseline), shortId(baseline.executionId))}
                </Link>
              ) : (
                COPY.baselineBody
              )
            ) : (
              COPY.baselineLater
            )}
          </Line>
          <Line
            n={4}
            testId="rl-ready-vary"
            title={COPY.vary}
            kind="recommended"
            state={vary ? "done" : "skipped"}
            action={
              hasAgent && (
                <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("run a check")}>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={!ctx.onStartRun || practiceKeys.length < 1 || !ctx.canEdit}
                    onClick={() => ctx.onStartRun?.(practiceKeys.slice(0, 3), 8)}
                  >
                    {COPY.varyRun}
                  </Button>
                </ViewerLock>
              )
            }
          >
            {hasAgent ? varyText() ?? COPY.varyBody : COPY.varyNoAgent}
          </Line>
          <Line n={5} testId="rl-ready-key" title={COPY.key} kind="required" state={keyDone ? "done" : "todo"}>
            <Stack spacing={1.25} sx={{ mt: 0.5 }}>
              <Stack direction="row" spacing={1} alignItems="center">
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.keyBody}</Typography>
              </Stack>
              {!key.data ? (
                <Box>
                  <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("make a trainer key")}>
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={!ctx.canEdit}
                      onClick={key.make}
                      startIcon={<Iconify icon="solar:key-linear" width={14} />}
                    >
                      {COPY.makeKey}
                    </Button>
                  </ViewerLock>
                </Box>
              ) : (
                <>
                  <Box>
                    <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}>Trainer key</Typography>
                    <CodeBlock code={key.data.apiKey} ariaLabel="Copy trainer key" />
                  </Box>
                  <Box>
                    <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}>Trainer secret</Typography>
                    {/* Sample values: the copy button copies the same not-real text. */}
                    <CodeBlock code={maskSecret(key.data.secretKey)} copyText={key.data.secretKey} ariaLabel="Copy trainer secret" />
                    <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
                      {COPY.keyOnce} {COPY.keySample}
                    </Typography>
                  </Box>
                  <Stack direction="row" spacing={1.5} alignItems="center">
                    <Button size="small" variant="outlined" color="inherit" onClick={check.check} startIcon={<Iconify icon="solar:shield-check-linear" width={14} />}>
                      {COPY.checkKey}
                    </Button>
                    {check.data?.ok && (
                      <Stack direction="row" spacing={0.75} alignItems="center" data-testid="rl-key-checked">
                        <Iconify icon="solar:check-circle-bold" width={16} sx={{ color: "status.success.fg" }} />
                        <Typography sx={{ typography: "s1" }}>{COPY.keyWorks(ctx.envName)}</Typography>
                      </Stack>
                    )}
                  </Stack>
                  {check.error && <RefusalNotice code={check.error.code} onAction={ctx.onAction} />}
                </>
              )}
              <Stack direction="row" spacing={1.5} alignItems="center">
                <Link component={RouterLink} to={paths.dashboard.keys} underline="hover" sx={{ typography: "s3", color: "text.secondary" }}>
                  {COPY.manageKeys}
                </Link>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.keyRoles}</Typography>
              </Stack>
            </Stack>
          </Line>
        </Stack>
      </Panel>

      <Typography data-testid="rl-ready-estimate-line" sx={{ typography: "s1", color: credits > cost.data.balance ? "status.warning.fg" : "text.secondary" }}>
        {COPY.estimateLine(num.format(credits), num.format(cost.data.balance))}
        {credits > cost.data.balance ? ` ${COPY.over}` : ""}
      </Typography>
      <Details what="cost and limits" testId="rl-ready-cost">
      <Box sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", lg: "1.4fr 1fr" }, alignItems: "start" }}>
        <Panel title={COPY.cost}>
          <Stack spacing={0.5} sx={{ mb: 1.5 }}>
            {[COPY.costYours, COPY.costOurs, COPY.costOpen].map((l) => (
              <Typography key={l} sx={{ typography: "s1", color: "text.secondary" }}>
                {l}
              </Typography>
            ))}
          </Stack>
          <Typography sx={{ typography: "m3", mb: 1 }}>{COPY.estimator}</Typography>
          <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", rowGap: 1, mb: 1.5 }}>
            {number(COPY.tasks, taskCount, setTasks)}
            {number(COPY.perTask, perTask, setPerTask)}
            {number(COPY.rounds, rounds, setRounds)}
          </Stack>
          <Typography data-testid="rl-estimate" sx={{ typography: "m1", fontVariantNumeric: "tabular-nums" }}>
            {COPY.estimate(num.format(attempts), num.format(credits))}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>
            {COPY.balance(num.format(cost.data.balance), cost.data.creditsPerAttempt)}
          </Typography>
        </Panel>
        <Panel title={COPY.limits}>
          <Stack spacing={0.75}>
            {[
              `${RL_LIMITS.liveSandboxes} private copies at once per organisation.`,
              `A copy can take up to ${RL_LIMITS.startMinutes} minutes to start.`,
              `An attempt ends after ${RL_LIMITS.idleMinutes} quiet minutes or ${RL_LIMITS.maxHours} hours.`,
              `Requests over ${RL_LIMITS.requestMb} MB are refused.`,
              "Chat agents only.",
            ].map((l) => (
              <Link
                key={l}
                component="button"
                type="button"
                underline="hover"
                onClick={() => ctx.troubleshoot("try")}
                sx={{ typography: "s1", color: "text.secondary", textAlign: "left" }}
              >
                {l}
              </Link>
            ))}
          </Stack>
        </Panel>
      </Box>
      </Details>
    </StageFrame>
  );
}
