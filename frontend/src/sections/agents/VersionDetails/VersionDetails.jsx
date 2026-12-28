import { Box, Divider, useTheme, Tab, Tabs } from "@mui/material";
import ErrorState from "src/components/error-state";
import { LoadingScreen } from "src/components/loading-screen";
import PropTypes from "prop-types";
import React from "react";
import AgentConfigurationView from "../AgentConfiguration/AgentConfigurationView";
import CallLogsView from "../CallLogs/CallLogsView";
import WorkflowView from "../Workflow/WorkflowView";
import { AGENT_TAB_IDS, AGENT_TYPES } from "../constants";
import { useParams } from "react-router";
import { useAgentVersionDetail } from "src/api/agents/agentDetail";
import { icon } from "../helper";
import { useUrlState } from "src/routes/hooks/use-url-state";
import PerformanceAnalyticsView from "../PerformanceAnalytics/PerformanceAnalyticsView";

const VersionDetails = ({ versionId, onVersionChange }) => {
  const theme = useTheme();
  const { agentDefinitionId } = useParams();
  const [activeTab, setActiveTab] = useUrlState(
    "activeTab",
    AGENT_TAB_IDS.AGENT_CONFIGURATION,
  );
  const {
    data: versionDetails,
    isError,
    refetch,
  } = useAgentVersionDetail(agentDefinitionId, versionId);
  const agentType =
    versionDetails?.configuration_snapshot?.agent_type ?? AGENT_TYPES.VOICE;

  const renderContent = (activeTab) => {
    if (!versionDetails) {
      return isError ? (
        <ErrorState
          title="Could not load this version"
          detail="Try again, or pick another version."
          onRetry={refetch}
        />
      ) : (
        <LoadingScreen
          variant="orbit"
          sx={{ height: "100%", minHeight: "50vh" }}
        />
      );
    }
    switch (activeTab) {
      case AGENT_TAB_IDS.PERFORMANCE_ANALYTICS:
        return <PerformanceAnalyticsView versionId={versionId} />;
      case AGENT_TAB_IDS.CALL_LOGS:
        return <CallLogsView agentType={agentType} versionId={versionId} />;
      case AGENT_TAB_IDS.WORKFLOW:
        return <WorkflowView />;
      default:
        return (
          <AgentConfigurationView
            key={versionId}
            agentDetails={versionDetails}
            onVersionChange={onVersionChange}
          />
        );
    }
  };

  const agentDetailsTabData = [
    {
      id: "AgentConfiguration",
      title: "Agent Configuration",
      icon: () => icon("agent_configuration"),
    },
    {
      id: "PerformanceAnalytics",
      title: "Performance Analytics",
      icon: () => icon("performance_analytics"),
    },
    {
      id: "CallLogs",
      title: agentType === AGENT_TYPES.CHAT ? "Chat Logs" : "Call Logs",
      icon: () => icon("call_logs"),
    },
    // {
    //   id: "Workflow",
    //   title: "Workflow",
    //   icon: () => icon("workflow"),
    // },
  ];

  const handleTabChange = (_, newValue) => {
    setActiveTab(newValue);
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {/* <AgentHeader /> */}
      <Divider sx={{ borderColor: "divider" }} />

      <Box
        sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}
      >
        <Tabs
          value={activeTab || agentDetailsTabData[0].id}
          onChange={handleTabChange}
          textColor="primary"
          sx={{
            boxShadow: "none",
            borderBottom: 1,
            borderColor: "divider",
            "& .MuiTabs-flexContainer": { gap: 0 },
            "& .MuiTab-root": {
              paddingX: theme.spacing(3),
              margin: theme.spacing(0),
              marginRight: `${theme.spacing(0)} !important`,
              minWidth: "auto",
              typography: "s1",
              transition: theme.transitions.create(
                ["color", "background-color"],
                {
                  duration: theme.transitions.duration.short,
                },
              ),
              "&:first-of-type": { marginLeft: 0 },
            },
          }}
        >
          {agentDetailsTabData.map((tab) => (
            <Tab
              key={tab.id}
              label={tab.title}
              icon={tab.icon()}
              value={tab.id}
              iconPosition="start"
            />
          ))}
        </Tabs>

        {/* Scrollable content */}
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", mt: 2 }}>
          {renderContent(activeTab)}
        </Box>
      </Box>
    </Box>
  );
};

VersionDetails.propTypes = {
  versionId: PropTypes.string,
  onVersionChange: PropTypes.func,
};

export default VersionDetails;
