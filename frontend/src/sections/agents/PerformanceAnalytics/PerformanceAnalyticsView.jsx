import { Box } from "@mui/material";
import PropTypes from "prop-types";
import React, { useState } from "react";
import { useParams } from "react-router";
import { useAgentTestAnalytics } from "src/api/agent-definition/agentDefinitions";
import EvalsCardGraphs from "src/sections/develop-detail/DatasetSummaryTab/EvalsCard/EvalsCardGraphs";
import CustomAgentTabs from "../CustomAgentTabs";

const ANALYTICS_MODES = [
  {
    label: "Live Analytics",
    value: "Live",
    disabled: true,
  },
  {
    label: "Test Analytics",
    value: "Test",
  },
];

const PerformanceAnalyticsView = ({ versionId }) => {
  const [analyticsMode, setAnalyticsMode] = useState("Test");
  const handleAnalyticsModeChange = (_event, newAnalyticsMode) => {
    if (newAnalyticsMode !== null && newAnalyticsMode !== undefined) {
      setAnalyticsMode(newAnalyticsMode);
    }
  };
  const { agentDefinitionId } = useParams();
  const { data, isPending, isLoading } = useAgentTestAnalytics(
    agentDefinitionId,
    versionId,
  );

  return (
    <Box display="flex" flexDirection="column" gap={2} px={2} py={1}>
      <CustomAgentTabs
        value={analyticsMode}
        onChange={handleAnalyticsModeChange}
        tabs={ANALYTICS_MODES}
      />
      <EvalsCardGraphs
        data={data}
        isPending={isPending}
        isLoading={isLoading}
        // datasetIndex={0}
        emptyComponent={<></>}
        showCriticalIssues={false}
        mode="simulate"
      />
    </Box>
  );
};

PerformanceAnalyticsView.propTypes = {
  versionId: PropTypes.string,
};

export default PerformanceAnalyticsView;
