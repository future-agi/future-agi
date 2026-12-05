import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, Box, Button, Stack, TextField, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import { paths } from "src/routes/paths";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { AGENT_VERSIONS_PARAM } from "src/sections/simulate/environments/workspace/helpers/useWorkspaceTab";
import { RUN_DIALOG_COPY } from "src/sections/simulate/environments/workspace/workspace.constants";

import StageFrame, { Panel } from "../components/StageFrame";
import { useEndpointExam, useTrainingRuns } from "../rlApi";
import { shortId, type RlCtx, examPair, examPicks } from "../rlContext";
import { rewardHealth } from "../rlHealth";
import { answerCopy, examAnswer, type ExamAnswer } from "../rlLogic";
import { RL_COPY } from "../rlTraining.constants";
import type { RlRunRow } from "../rlTypes";

const COPY = Object.freeze({
  title: "Exam and ship",
  point: "Point us at the trained AI",
  modelSteps: [
    "Serve the trained model at an address.",
    "Set the agent's model address to it. This makes a new agent version.",
    "Run the exam on the test split with that agent version.",
  ],
  changeAgent: "Change agent settings",
  runExam: "Run the exam",
  address: "The address the trained model answers on",
  addressHint: "Public https, OpenAI's chat format.",
  refEval:
    "We run a plain reference agent loop on our side with your model's address, for your starting model and your trained one, so the comparison is fair. This measures the model, not your full agent. To score your full agent, connect it from GitHub or an upload and use 'Future AGI runs my agent'.",
  refused: "Your trainer can never open exam tasks. That is why the exam runs here, on our side.",
  compare: "Compare with baseline",
  notLocked: "Lock first, in step 3.",
  openSplit: "Open step 3",
  running: "Your exam is running.",
  openRun: "Open run",
  ship: "What \"ship\" means here",
  shipLines: [
    "You deploy the model yourself. Future AGI has no promote or rollback button yet.",
    "Keep the address of the model you shipped; the next exam should compare against it.",
    "Then carry on: new failures become new scenarios.",
  ],
  shortcut: "Practice grades rose but the exam didn't. The AI may have found a shortcut. Read a few passing attempts before training more.",
  goBaseline: "Set the baseline in step 5",
});

const pctOf = (n: number) => `${Math.round(n * 100)}%`;


const SEVERITY: Record<ExamAnswer, "success" | "warning" | "info"> = {
  better: "success",
  not_better: "warning",
  too_close: "info",
  no_baseline: "info",
};

const notScoredOf = (r: RlRunRow | null) => (r ? (r.skipped || 0) + (r.errored || 0) : 0);

export default function ExamStage({ ctx }: { ctx: RlCtx }) {
  const navigate = useNavigate();
  const { env, locked, route } = ctx;
  const examTasks = locked?.test ?? 0;
  const endpoint = useEndpointExam(env.id, examTasks);
  const training = useTrainingRuns(env.id);
  const [url, setUrl] = useState("https://your-model-server.example.com/v1");
  const modelOnly = route === "model_only";

  // Model only: real runs on this lock's exam tasks. The oldest is the baseline
  // from step 5; the exam is the newest on a different agent version.
  const { baseline: baselineRun, exam: examRun, running } = examPair(ctx.runs, locked?.id ?? null);

  let baseline: number | null;
  let trained: number | null;
  if (modelOnly) {
    baseline = baselineRun?.passRate != null ? baselineRun.passRate / 100 : null;
    trained = examRun?.passRate != null ? examRun.passRate / 100 : null;
  } else {
    baseline = endpoint.data ? endpoint.data.baseline : null;
    trained = endpoint.data ? endpoint.data.trained : null;
  }
  const hasResult = trained != null || (!modelOnly && Boolean(endpoint.data));
  const answer = examAnswer(baseline, trained, examTasks);
  const run = training.data[0] ?? null;
  const shortcut =
    run && answer !== "better" && rewardHealth([], run && trained != null && baseline != null ? { ...run, exam: { baseline, trained } } : null).some((c) => c.id === "shortcut");

  const startExam = () => {
    if (modelOnly) ctx.onStartRun?.(undefined, 1, { initialPicks: examPicks(locked) });
    else endpoint.run();
  };
  const validUrl = /^https:\/\/\S+$/.test(url.trim());

  if (!locked) {
    return (
      <StageFrame stage="exam" title={COPY.title} cli={ctx.cli} onTroubleshoot={ctx.troubleshoot}>
        <Panel>
          <Stack direction="row" spacing={1.5} alignItems="center">
            <Typography sx={{ typography: "s1", color: "text.secondary", flex: 1 }}>{COPY.notLocked}</Typography>
            <Button size="small" variant="contained" color="primary" onClick={() => ctx.go("split")}>
              {COPY.openSplit}
            </Button>
          </Stack>
        </Panel>
      </StageFrame>
    );
  }

  return (
    <StageFrame
      stage="exam"
      title={COPY.title}
      cli={{ ...ctx.cli, agentVersion: ctx.agentVersionId }}
      onTroubleshoot={ctx.troubleshoot}
      primary={
        <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("run the exam")}>
          <Button
            size="small"
            variant="contained" color="primary"
            disabled={!ctx.canEdit || examTasks < 1 || (modelOnly ? !ctx.onStartRun : !validUrl || endpoint.isPending)}
            onClick={startExam}
            startIcon={<Iconify icon="solar:diploma-linear" width={14} />}
            data-testid="rl-exam-run"
          >
            {COPY.runExam}
          </Button>
        </ViewerLock>
      }
    >
      <Panel title={COPY.point}>
        {modelOnly ? (
          <Stack spacing={1}>
            <Stack component="ol" spacing={0.5} sx={{ m: 0, pl: 2.25 }}>
              {COPY.modelSteps.map((s) => (
                <Typography component="li" key={s} sx={{ typography: "s1" }}>
                  {s}
                </Typography>
              ))}
            </Stack>
            <Box>
              <Button size="small" variant="outlined" color="inherit" onClick={() => ctx.onGo?.("overview", { [AGENT_VERSIONS_PARAM]: "open" })}>
                {COPY.changeAgent}
              </Button>
            </Box>
          </Stack>
        ) : (
          <Stack spacing={1}>
            <TextField
              size="small"
              label={COPY.address}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              helperText={validUrl ? COPY.addressHint : "Enter a public https address."}
              error={!validUrl}
            />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>{COPY.refEval}</Typography>
          </Stack>
        )}
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>
          {examTasks} exam tasks from lock {locked.label}. {COPY.refused}
        </Typography>
        {examTasks < 1 && (
          <Typography sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}>{RUN_DIALOG_COPY.split.empty("test")}</Typography>
        )}
      </Panel>

      {modelOnly && running && (
        <Panel>
          <Stack direction="row" spacing={1.5} alignItems="center">
            <Typography sx={{ typography: "s1", flex: 1 }}>{COPY.running}</Typography>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() =>
                env.platform?.runTestId && navigate(paths.dashboard.simulate.environments.execution(env.id, env.platform.runTestId, running.executionId))
              }
            >
              {COPY.openRun}
            </Button>
          </Stack>
        </Panel>
      )}
      {!modelOnly && endpoint.isPending && <Typography sx={{ typography: "s1", color: "text.secondary" }}>Scoring on the exam tasks…</Typography>}

      {(hasResult || baseline != null) && (
        <Stack spacing={1.5} data-testid="rl-exam-result">
          <MetricStrip
            items={[
              { label: "Baseline", value: baseline == null ? "-" : pctOf(baseline), hint: modelOnly && baselineRun ? `${notScoredOf(baselineRun)} not scored` : undefined },
              {
                label: "Trained",
                value: trained == null ? "-" : pctOf(trained),
                change: trained != null && baseline != null ? `${trained >= baseline ? "+" : ""}${Math.round((trained - baseline) * 100)} points` : undefined,
                trend: trained != null && baseline != null ? (trained > baseline ? "better" : trained < baseline ? "worse" : "flat") : undefined,
                hint: modelOnly && examRun ? `${notScoredOf(examRun)} not scored` : undefined,
              },
              { label: "Exam tasks", value: String(examTasks) },
            ]}
          />
          {(hasResult || answer === "no_baseline") && (
            <Alert
              severity={SEVERITY[answer]}
              data-testid={`rl-exam-answer-${answer}`}
              action={
                answer === "no_baseline" ? (
                  <Button size="small" color="inherit" onClick={() => ctx.go("ready")}>
                    {COPY.goBaseline}
                  </Button>
                ) : undefined
              }
            >
              {answerCopy(answer, baseline, trained, examTasks)}
            </Alert>
          )}
          {shortcut && <Alert severity="warning">{COPY.shortcut}</Alert>}
          {modelOnly && examRun && baselineRun && (
            <Box>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => navigate(paths.dashboard.simulate.environments.compare(env.id, [examRun.executionId, baselineRun.executionId]))}
                data-testid="rl-exam-compare"
              >
                {COPY.compare}
              </Button>
              <Typography component="span" sx={{ typography: "s3", color: "text.tertiary", ml: 1 }}>
                Run {shortId(examRun.executionId)} against run {shortId(baselineRun.executionId)}
              </Typography>
            </Box>
          )}
          {!modelOnly && hasResult && (
            <Box>
              <Button size="small" variant="outlined" color="inherit" disabled data-testid="rl-exam-compare">
                {COPY.compare}
              </Button>
              <Typography component="span" sx={{ typography: "s3", color: "text.tertiary", ml: 1 }}>
                Opens the run compare page once the exam on a model address makes real runs.
              </Typography>
            </Box>
          )}
        </Stack>
      )}

      <Panel title={COPY.ship}>
        <Stack spacing={0.5}>
          {COPY.shipLines.map((l) => (
            <Typography key={l} sx={{ typography: "s1", color: "text.secondary" }}>
              {l}
            </Typography>
          ))}
        </Stack>
      </Panel>
    </StageFrame>
  );
}
