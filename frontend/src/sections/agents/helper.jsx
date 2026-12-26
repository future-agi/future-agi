import React from "react";
import SvgColor from "src/components/svg-color";

// Other screens still read these through this file.
export {
  useCallExecutionDetail,
  useCallLogs,
  useVoiceCallDetail,
} from "src/api/agents/callLogs";
export {
  createAgentDefinitionSchema,
  defaultAgentDefinitionValues,
  stepFields,
} from "./agentDefinitionSchema";
export {
  getAgentLatencyFilterValue,
  getCallLogsColumnDefs,
} from "./CallLogs/callLogsColumns";
export { generateEvalColumnsFromConfig } from "./CallLogs/voiceEvalColumns";

export const agentDefinitionSections = [
  {
    id: "basic-info",
    title: "Basic Info",
  },
  {
    id: "configuration",
    title: "Configuration",
  },
  {
    id: "behavior-config",
    title: "Behaviour",
  },
];

export const emptyAgentSteps = [
  {
    id: "agent-definition",
    title: "Agent Definition",
    subtitle:
      "Set up and manage AI agent configuration for testing and communication",
    icon: "/assets/icons/navbar/ic_project.svg",
  },
  {
    id: "agent-scenarios",
    title: "Agent Scenarios",
    subtitle: "Create and customize test scenarios for your AI agents",
    icon: "/assets/icons/navbar/ic_sessions.svg",
  },
  {
    id: "tests-and-observability",
    title: "Tests and Observability",
    subtitle: "Monitor, test, and analyze your AI agent's performance",
    icon: "/assets/icons/navbar/ic_run.svg",
  },
];

export const icon = (name) => (
  <SvgColor
    src={`/assets/icons/agent/${name}.svg`}
    sx={{ width: 14, height: 14 }}
  />
);
