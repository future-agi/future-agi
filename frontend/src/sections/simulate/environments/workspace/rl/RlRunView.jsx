import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Skeleton, Stack, Tab } from "@mui/material";
import { CustomTabs } from "src/components/tabs/tabs";
import { rlTrainingKeys } from "src/api/rl-training/keys";
import { useTrainingRun } from "src/api/rl-training/trainingRuns";
import {
  useRunAttempts,
  useRunLogs,
  useRunPassRules,
} from "src/api/rl-training/runDetail";
import RlRunHeader, { RlRunCrumb } from "./runView/RlRunHeader";
import RlPassRateCard, { RlChartFrame } from "./runView/RlPassRateCard";
import RlScenariosTab from "./runView/RlScenariosTab";
import RlPassRulesTab from "./runView/RlPassRulesTab";
import RlAttemptsTab from "./runView/RlAttemptsTab";
import RlLogsTab from "./runView/RlLogsTab";
import RlAttemptDrawer from "./RlAttemptDrawer";
import { RlTabError } from "./runView/RlTabStates";
import { RL_RUN_VIEW_COPY, runTitle } from "./rl.constants";
import useOpenRunsRefresh from "./useOpenRunsRefresh";

const COPY = RL_RUN_VIEW_COPY;

/*
  One training run, in place of the list: its numbers, its pass rate by round, then
  Scenarios, Pass rules, Attempts and Logs. Each tab reads on its own, so a tab shows
  while the header still loads. A failed run read is the one error, with Back above it.
*/
export default function RlRunView({
  env,
  runId,
  runsCanStart = false,
  onBack,
}) {
  const run = useTrainingRun(env.id, runId);
  useOpenRunsRefresh(
    [rlTrainingKeys.run(env.id, runId)],
    run.data ? [run.data] : [],
    { runsCanStart },
  );
  const [tab, setTab] = useState("scenarios");
  // The Attempts tab's result filter.
  const [result, setResult] = useState("all");
  // The open attempt stays set while its drawer closes, so the close animates.
  const [attempt, setAttempt] = useState(null);
  const [attemptOpen, setAttemptOpen] = useState(false);
  // A benchmark's own grader decides, so it has no pass rules of ours.
  const withRules = !env.benchmarkRelease;
  // Each tab's first read starts with the run, under the tab's own key, so switching tabs
  // finds it cached instead of flashing a skeleton (G5).
  useRunPassRules(env.id, runId, { enabled: withRules });
  useRunAttempts(env.id, runId);
  useRunLogs(env.id, runId);

  if (run.isError && !run.data) {
    return (
      <Stack spacing={2} data-testid="rl-run-view">
        <RlRunCrumb onBack={onBack} />
        <RlTabError
          title={COPY.loadError}
          error={run.error}
          onRetry={() => run.refetch()}
        />
      </Stack>
    );
  }

  const data = run.data ?? null;
  const openAttempt = (next) => {
    setAttempt(next);
    setAttemptOpen(true);
  };
  return (
    <Stack spacing={2} data-testid="rl-run-view">
      <RlRunCrumb
        name={data ? runTitle(data) : undefined}
        loading={!data}
        onBack={onBack}
      />
      <RlRunHeader env={env} run={data} onBack={onBack} />
      {/* No rounds, no curve: untagged attempts and unlabelled runs have none. */}
      {!data ? (
        <RlChartFrame>
          {/* The chart's 140px and its legend line. */}
          <Skeleton
            variant="rounded"
            height={160}
            sx={{ bgcolor: "divider" }}
          />
        </RlChartFrame>
      ) : (
        data.byRound.some((row) => row.round != null) && (
          <RlPassRateCard name={runTitle(data)} byRound={data.byRound} />
        )
      )}

      <Box>
        <CustomTabs
          value={tab}
          onChange={(_, next) => setTab(next)}
          sx={{ mb: 1.5 }}
        >
          <Tab value="scenarios" label={COPY.tabs.scenarios} />
          {withRules && <Tab value="rules" label={COPY.tabs.rules} />}
          <Tab value="attempts" label={COPY.tabs.attempts} />
          <Tab value="logs" label={COPY.tabs.logs} />
        </CustomTabs>
        {tab === "scenarios" && <RlScenariosTab envId={env.id} runId={runId} />}
        {tab === "rules" && <RlPassRulesTab envId={env.id} runId={runId} />}
        {tab === "attempts" && (
          <RlAttemptsTab
            envId={env.id}
            runId={runId}
            result={result}
            onResult={setResult}
            onOpenAttempt={openAttempt}
          />
        )}
        {tab === "logs" && <RlLogsTab envId={env.id} runId={runId} />}
      </Box>
      <RlAttemptDrawer
        envId={env.id}
        attempt={attempt}
        open={attemptOpen}
        onClose={() => setAttemptOpen(false)}
      />
    </Stack>
  );
}

RlRunView.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    benchmarkRelease: PropTypes.object,
  }).isRequired,
  runId: PropTypes.string.isRequired,
  runsCanStart: PropTypes.bool,
  onBack: PropTypes.func.isRequired,
};
