import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Skeleton, Stack } from "@mui/material";

import InsightsEmpty from "src/sections/projects/Insights/InsightsEmpty";
import { insightsErrorMessage } from "src/sections/projects/Insights/insightsApi";
import { ErrorState } from "src/sections/projects/Insights/parts";

import useRunCallIndex from "../evaluate/useRunCallIndex";
import NewRunReport from "./NewRunReport";
import RunReportRail from "./RunReportRail";
import RunReportView from "./RunReportView";
import { useRunInsightsConfigs } from "src/api/simulate-environments/runInsights";
import { templateOfReport } from "./runInsightsModel";

/*
  The run's Insights tab: Observe's Insights over this run's trials. Saved
  reports and the templates on the left; on the right a report, the builder,
  or the shared empty state. Nothing is spent until a preview or Run report.
*/
const RAIL_WIDTH = 224;

export default function RunInsightsTab({
  executionId,
  runLabel,
  disabledReason = null,
  onOpenCall,
  onShowCalls,
  onImproveAgent,
}) {
  const configs = useRunInsightsConfigs(executionId);
  const calls = useRunCallIndex(executionId);
  const list = configs.data || [];
  const [picked, setPicked] = useState(null);
  // The run a report was just started on: its view opens on it at once, not on the last run
  // the list still names until it refetches. {configId, runId}.
  const [started, setStarted] = useState(null);
  // {templateId, question?, configId?}: the builder, open only when the
  // person asks for it.
  const [building, setBuilding] = useState(null);
  // A report just started opens at once, before the list has it.
  const openId = building ? null : picked || list[0]?.id || null;

  const build = (templateId) => setBuilding({ templateId });
  const open = (id) => {
    setPicked(id);
    setBuilding(null);
  };
  const runAgain = (config) =>
    setBuilding({
      templateId: templateOfReport(config).id,
      question: config.question,
      configId: config.id,
    });

  let content;
  if (building)
    content = (
      <NewRunReport
        key={`${building.templateId}-${building.configId || ""}`}
        executionId={executionId}
        runLabel={runLabel}
        initial={building}
        disabledReason={disabledReason}
        onCancel={() => setBuilding(null)}
        onStarted={(configId, runId) => {
          setStarted({ configId, runId });
          open(configId);
        }}
      />
    );
  else if (configs.isLoading)
    content = (
      <Stack spacing={1.5} sx={{ maxWidth: 760 }}>
        <Skeleton variant="text" width={320} height={32} />
        <Skeleton variant="rounded" height={96} />
        <Skeleton variant="rounded" height={160} />
      </Stack>
    );
  else if (configs.isError)
    content = (
      <ErrorState
        message={insightsErrorMessage(
          configs.error,
          "This run's reports could not be loaded.",
        )}
        onRetry={() => configs.refetch()}
      />
    );
  else if (!openId)
    content = (
      <InsightsEmpty
        description="A report reads this run's trials, groups them into categories and cites the trials behind every number."
        onNew={() => build("failures")}
      />
    );
  else
    content = (
      <RunReportView
        key={openId}
        configId={openId}
        startedRunId={started?.configId === openId ? started.runId : null}
        onStartedSeen={() => setStarted(null)}
        executionId={executionId}
        runLabel={runLabel}
        calls={calls}
        disabledReason={disabledReason}
        onRunAgain={runAgain}
        onOpenCall={onOpenCall}
        onShowCalls={onShowCalls}
        onImproveAgent={onImproveAgent}
      />
    );

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "minmax(0, 1fr)",
          md: `${RAIL_WIDTH}px minmax(0, 1fr)`,
        },
        columnGap: 3,
        rowGap: 2,
        alignItems: "stretch",
      }}
    >
      <RunReportRail
        reports={list}
        selectedId={openId}
        onOpen={(id) => {
          // Choosing a report leaves the one just started: it reads its own latest run again.
          setStarted(null);
          open(id);
        }}
        onNew={build}
      />

      <Box sx={{ minWidth: 0 }}>{content}</Box>
    </Box>
  );
}

RunInsightsTab.propTypes = {
  executionId: PropTypes.string.isRequired,
  runLabel: PropTypes.string.isRequired,
  // Why reports can't be started here (a viewer, a run still going), or null.
  disabledReason: PropTypes.string,
  onOpenCall: PropTypes.func.isRequired,
  // Shows the given calls in the run's calls table.
  onShowCalls: PropTypes.func.isRequired,
  // A finding's Improve agent: ({callIds, scenarioKeys, brief}). Absent, the
  // button is not shown.
  onImproveAgent: PropTypes.func,
};
