import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import {
  Autocomplete,
  Box,
  Button,
  CircularProgress,
  FormControlLabel,
  Link,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import ScenarioDrawer from "src/sections/simulate/environments/workspace/scenarios/ScenarioDrawer";

import AttemptView from "../components/AttemptView";
import RefusalNotice from "../components/RefusalNotice";
import StageFrame, { Panel } from "../components/StageFrame";
import { useTryTask, type TryPlayer } from "../rlApi";
import { runFinished, runPct, shortId, type RlCtx } from "../rlContext";
import { RL_COPY, RL_LIMITS } from "../rlTraining.constants";
import type { RlScenario } from "../rlTypes";

type Player = "agent" | TryPlayer;

const COPY = Object.freeze({
  title: "Try a task",
  task: "Task (scenario)",
  examLocked: "Exam tasks stay unseen. They run in step 9.",
  openScenario: "Open full scenario",
  who: "Who plays the agent",
  agentChoice: (name: string) => `This environment's agent: ${name}`,
  stockChoice: (name: string) => `A stock model: ${name}`,
  myModel: "My model",
  modelUrl: "Model address",
  modelUrlHint: "The web address your model answers on. It must speak the same format as OpenAI's chat API.",
  keyName: "Key name for your model server",
  cost: "Cost and where it is saved",
  costAgent: "Uses credits like one chat simulation.",
  costStock: (n: number) => `About ${n} ${n === 1 ? "credit" : "credits"}.`,
  costMine: "Uses credits like one chat simulation. Your model server's cost is yours.",
  savedRun: "Saved as a normal run in the Runs tab.",
  savedAttempt: "Saved as a practice attempt under Results, labelled Try.",
  run: "Run this task",
  runHintAgent: "Opens the run dialog with this one task and one repeat. The run appears in the Runs tab.",
  runHintSample: "Plays the task here. The result appears on the right.",
  again: "Try another task",
  before: [
    "A private copy of the environment starts",
    "A simulated customer writes",
    "The agent answers and uses tools",
    "Each pass rule (sub-goal) is checked",
  ],
  starting: "Starting a private copy of the environment…",
  startingHint: "This can take a few minutes the first time.",
  grading: "Grading…",
  liveWaiting: "The run dialog opened with this scenario. Start it there; your try shows here once it is a run.",
  liveRunning: "Your try is running",
  liveDone: (pass: string) => `Your try finished: ${pass} passed.`,
  openRun: "Open run",
  seeChecks: "See transcript and checks",
  openResults: "Open in Results",
  retryIn: (s: number) => `Trying again in ${s} s.`,
  empty: "This environment has no scenarios yet.",
  addScenarios: "Add scenarios",
  brief: {
    situation: "The customer's situation",
    customer: "Simulated customer",
    rules: "Pass rules (sub-goals)",
    turns: "Turn limit",
    mustPass: "Must pass",
  },
});

function Brief({ s }: { s: RlScenario }) {
  const row = (label: string, value: string | null) =>
    value ? (
      <Box sx={{ display: "grid", gridTemplateColumns: "140px minmax(0, 1fr)", gap: 1 }}>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{label}</Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary", overflowWrap: "anywhere" }}>{value}</Typography>
      </Box>
    ) : null;
  return (
    <Stack spacing={0.5} data-testid="rl-try-brief">
      {row(COPY.brief.situation, s.instruction || null)}
      {row(COPY.brief.customer, [s.personaName, s.personality].filter(Boolean).join(", ") || null)}
      {row(COPY.brief.rules, s.ruleLabels.join("; ") || "None")}
      {row(COPY.brief.turns, s.maxTurns != null ? String(s.maxTurns) : null)}
      {s.mustPass && row(COPY.brief.mustPass, "Yes. This scenario blocks a release.")}
    </Stack>
  );
}

export default function TryStage({ ctx }: { ctx: RlCtx }) {
  const navigate = useNavigate();
  const { env, scenarios, sets, locked, journey } = ctx;
  const tryTask = useTryTask(ctx.dataEnv);
  const practice = scenarios.filter((s) => !s.draft && (!locked || sets[s.key] !== "test"));
  const [key, setKey] = useState<string | null>(practice[0]?.key ?? null);
  const scenario = scenarios.find((s) => s.key === key) ?? practice[0] ?? null;
  const [openRow, setOpenRow] = useState<unknown>(null);
  const hasAgent = Boolean(env.testSubject);
  const options: Player[] = [
    ...(hasAgent ? (["agent"] as Player[]) : []),
    ...(ctx.fit.wholeAgent !== "no" ? (["stock"] as Player[]) : []),
    ...(ctx.fit.modelOnly === "yes" ? (["my_model"] as Player[]) : []),
  ];
  const [player, setPlayer] = useState<Player>(hasAgent ? "agent" : "stock");
  const [modelUrl, setModelUrl] = useState("https://your-model-server.example.com/v1");
  const [keyName, setKeyName] = useState("MODEL_API_KEY");
  const [retry, setRetry] = useState<number | null>(null);

  // The try launched through the real run dialog, found again in the runs list.
  const lastTry = journey.lastTry;
  const liveRun = useMemo(() => {
    if (!lastTry || lastTry.player !== "agent") return null;
    const since = new Date(lastTry.at).getTime() - 60_000;
    return (
      ctx.runs.find(
        (r) =>
          (!lastTry.scenarioKey || r.scenarioIds.includes(lastTry.scenarioKey)) &&
          r.scenarioIds.length === 1 &&
          (!r.startedAt || new Date(r.startedAt).getTime() >= since),
      ) ?? null
    );
  }, [ctx.runs, lastTry]);

  // All copies busy: count down, then try again by itself.
  const busy = tryTask.error?.code === "rl_session_limit";
  useEffect(() => {
    if (!busy) {
      setRetry(null);
      return undefined;
    }
    setRetry(RL_LIMITS.retryAfterSeconds);
    const t = setInterval(() => setRetry((s) => (s == null ? null : Math.max(0, s - 1))), 1000);
    return () => clearInterval(t);
  }, [busy]);
  // At zero, try the same task again, once per countdown.
  useEffect(() => {
    if (!busy || retry !== 0 || !lastTry || (lastTry.player !== "stock" && lastTry.player !== "my_model")) return;
    setRetry(null);
    const again: TryPlayer = lastTry.player;
    tryTask.run(lastTry.scenarioKey, again, again === "my_model" ? modelUrl : undefined);
  }, [busy, retry, lastTry, tryTask, modelUrl]);

  const run = () => {
    if (!scenario) return;
    if (player === "agent") {
      journey.set({ lastTry: { scenarioKey: scenario.key, at: new Date().toISOString(), player: "agent" } });
      ctx.onStartRun?.([scenario.key], 1);
      return;
    }
    journey.set({ lastTry: { scenarioKey: scenario.key, at: new Date().toISOString(), player } });
    tryTask.run(scenario.key, player, player === "my_model" ? modelUrl : undefined);
  };

  if (!ctx.scenariosLoading && !scenarios.length) {
    return (
      <StageFrame stage="try" title={COPY.title} onTroubleshoot={ctx.troubleshoot}>
        <EmptyState
          icon="solar:list-check-linear"
          title={COPY.empty}
          action={
            <Button size="small" variant="contained" color="primary" onClick={() => ctx.onGo?.("scenarios")}>
              {COPY.addScenarios}
            </Button>
          }
        />
      </StageFrame>
    );
  }

  const sampleDone = tryTask.phase === "done" && tryTask.data;
  const openRun = (executionId: string) =>
    env.platform?.runTestId && navigate(paths.dashboard.simulate.environments.execution(env.id, env.platform.runTestId, executionId));

  const runButton = (
    <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("run a try")}>
      <Button
        size="medium"
        variant="contained" color="primary"
        disabled={!scenario || tryTask.isLoading || !ctx.canEdit || (player === "agent" && !ctx.onStartRun)}
        onClick={run}
        startIcon={<Iconify icon="solar:play-linear" width={14} />}
      >
        {COPY.run}
      </Button>
    </ViewerLock>
  );

  let right;
  if (tryTask.error && player !== "agent") {
    const code = tryTask.error.code === "sandbox_start_timed_out" ? "sandbox_start_timed_out" : tryTask.error.code;
    right = (
      <Stack spacing={1}>
        <RefusalNotice code={code} onAction={ctx.onAction} />
        {busy && retry != null && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }} data-testid="rl-try-retry">
            {COPY.retryIn(retry)}
          </Typography>
        )}
      </Stack>
    );
  } else if (player !== "agent" && tryTask.data && tryTask.phase !== "idle") {
    const playing = tryTask.phase === "starting" || tryTask.phase === "playing";
    right = (
      <Stack spacing={1.25}>
        {tryTask.phase === "starting" && (
          <Stack direction="row" spacing={1} alignItems="center" data-testid="rl-try-starting">
            <CircularProgress size={14} />
            <Box>
              <Typography sx={{ typography: "s1" }}>{COPY.starting}</Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.startingHint}</Typography>
            </Box>
          </Stack>
        )}
        <AttemptView
          attempt={tryTask.data}
          shown={playing ? tryTask.shown : undefined}
          savedAs={
            sampleDone ? (
              <span>
                {COPY.savedAttempt}{" "}
                <Link component="button" type="button" underline="hover" onClick={() => ctx.go("results")} sx={{ typography: "s3" }}>
                  {COPY.openResults}
                </Link>
              </span>
            ) : null
          }
        />
        {tryTask.phase === "playing" && tryTask.shown >= tryTask.data.transcript.length - 1 && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>{COPY.grading}</Typography>
        )}
        {sampleDone && (
          <Box>
            <Button size="small" variant="outlined" color="inherit" onClick={tryTask.reset}>
              {COPY.again}
            </Button>
          </Box>
        )}
      </Stack>
    );
  } else if (player === "agent" && lastTry?.player === "agent") {
    right = liveRun ? (
      <Stack spacing={1} data-testid="rl-try-live">
        <Typography sx={{ typography: "s1", fontWeight: 500 }}>
          {runFinished(liveRun) ? COPY.liveDone(runPct(liveRun)) : COPY.liveRunning}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {liveRun.label ?? `Run ${shortId(liveRun.executionId)}`} in Runs · {liveRun.passed} passed · {liveRun.failed} failed
          {liveRun.skipped ? ` · ${liveRun.skipped} not scored` : ""}
        </Typography>
        <Stack direction="row" spacing={1}>
          <Button size="small" variant="outlined" color="inherit" onClick={() => openRun(liveRun.executionId)}>
            {runFinished(liveRun) ? COPY.seeChecks : COPY.openRun}
          </Button>
        </Stack>
      </Stack>
    ) : (
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.liveWaiting}</Typography>
    );
  } else {
    right = (
      <Stack spacing={1} aria-label="What happens in a try">
        {COPY.before.map((step, i) => (
          <Stack key={step} direction="row" spacing={1} alignItems="center">
            <Box
              sx={{
                width: 20,
                height: 20,
                borderRadius: "50%",
                border: "1px solid",
                borderColor: "divider",
                display: "grid",
                placeItems: "center",
                typography: "s3",
                color: "text.secondary",
                flexShrink: 0,
              }}
            >
              {i + 1}
            </Box>
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>{step}</Typography>
          </Stack>
        ))}
      </Stack>
    );
  }

  const costLine: Record<Player, ReactNode> = {
    agent: (
      <Stack direction="row" spacing={1} alignItems="center">
        <span>{COPY.costAgent}</span>
      </Stack>
    ),
    stock: (
      <Stack direction="row" spacing={1} alignItems="center">
        <span>{COPY.costStock(tryTask.stockModel.credits)}</span>
      </Stack>
    ),
    my_model: (
      <Stack direction="row" spacing={1} alignItems="center">
        <span>{COPY.costMine}</span>
      </Stack>
    ),
  };

  return (
    <StageFrame
      stage="try"
      title={COPY.title}
      cli={{ ...ctx.cli, scenarioKey: scenario?.key ?? null }}
      onNext={ctx.go}
      onTroubleshoot={ctx.troubleshoot}
      quietNext
    >
      <Box sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", lg: "minmax(0, 1fr) minmax(0, 1.2fr)" }, alignItems: "start" }}>
        <Panel>
          <Stack spacing={2}>
            <Box>
              <Autocomplete
                size="small"
                options={scenarios.filter((s) => !s.draft)}
                value={scenario}
                onChange={(_, v) => {
                  setKey(v?.key ?? null);
                  tryTask.reset();
                }}
                getOptionLabel={(o) => o.name}
                isOptionEqualToValue={(a, b) => a.key === b.key}
                getOptionDisabled={(o) => Boolean(locked) && sets[o.key] === "test"}
                renderOption={(props, o) => (
                  <Box component="li" {...props} key={o.key}>
                    <Box sx={{ minWidth: 0 }}>
                      <Typography sx={{ typography: "s1" }}>{o.name}</Typography>
                      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                        {o.useCase} · {o.ruleIds.length} pass {o.ruleIds.length === 1 ? "rule" : "rules"}
                        {locked && sets[o.key] === "test" ? " · Exam" : ""}
                      </Typography>
                    </Box>
                  </Box>
                )}
                renderInput={(params) => <TextField {...params} label={COPY.task} />}
              />
              {locked && <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>{COPY.examLocked}</Typography>}
            </Box>
            {scenario && (
              <Box>
                <Brief s={scenario} />
                <Link component="button" type="button" underline="hover" onClick={() => setOpenRow(scenario.row)} sx={{ typography: "s3", mt: 0.75 }}>
                  {COPY.openScenario}
                </Link>
              </Box>
            )}
            <Box>
              <Typography sx={{ typography: "m3", mb: 0.5 }}>{COPY.who}</Typography>
              <RadioGroup
                value={player}
                onChange={(e) => {
                  setPlayer(e.target.value as Player);
                  tryTask.reset();
                }}
              >
                {options.map((p) => (
                  <FormControlLabel
                    key={p}
                    value={p}
                    control={<Radio size="small" />}
                    label={
                      <Typography sx={{ typography: "s1" }}>
                        {p === "agent"
                          ? COPY.agentChoice(
                              [env.testSubject?.name || "Agent", env.testSubject?.active_version].filter(Boolean).join(" · "),
                            )
                          : p === "stock"
                            ? COPY.stockChoice(tryTask.stockModel.name)
                            : COPY.myModel}
                      </Typography>
                    }
                  />
                ))}
              </RadioGroup>
              {player === "my_model" && (
                <Stack spacing={1.25} sx={{ mt: 1 }}>
                  <TextField size="small" label={COPY.modelUrl} value={modelUrl} onChange={(e) => setModelUrl(e.target.value)} helperText={COPY.modelUrlHint} />
                  <TextField size="small" label={COPY.keyName} value={keyName} onChange={(e) => setKeyName(e.target.value)} />
                </Stack>
              )}
            </Box>
            <Box>
              <Typography sx={{ typography: "m3", mb: 0.5 }}>{COPY.cost}</Typography>
              <Box sx={{ typography: "s1", color: "text.secondary" }} data-testid="rl-try-cost">
                {costLine[player]}
              </Box>
              <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
                {COPY.savedAttempt}
              </Typography>
            </Box>
            <Box sx={{ pt: 1, borderTop: "1px solid", borderColor: "divider" }} data-testid="rl-try-run">
              {runButton}
              <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
                {player === "agent" ? COPY.runHintAgent : COPY.runHintSample}
              </Typography>
            </Box>
          </Stack>
        </Panel>
        <Panel testId="rl-try-result">{right}</Panel>
      </Box>
      <ScenarioDrawer envId={env.id} row={openRow as never} onClose={() => setOpenRow(null)} locked />
    </StageFrame>
  );
}
