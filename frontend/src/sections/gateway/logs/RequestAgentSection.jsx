import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { asText } from "./autoDecision";
import { DetailRow, DetailSection } from "../components/frame/DetailRows";
import RunLink from "./RunLink";
import CopyReference from "./CopyReference";

// The agent context a request carried (its run ids), with each run linked to
// its run page. Renders nothing for a request without one.

const RUN_FIELDS = [
  ["run_id", "Run"],
  ["parent_run_id", "Parent run"],
  ["root_run_id", "Root run"],
];

const TEXT_FIELDS = [
  ["task_id", "Task"],
  ["workflow", "Workflow"],
  ["step", "Step"],
  ["turn", "Turn"],
  ["env", "Environment"],
  ["budget_scope", "Budget scope"],
];

export default function RequestAgentSection({ log }) {
  if (log.agent_recorded === false) {
    return (
      <DetailSection title="Agent">
        <Typography typography="s2" color="text.secondary">
          Not recorded. This request named its agent, and it was stored before
          request logs kept the run, agent and step.
        </Typography>
      </DetailSection>
    );
  }
  const agent = log.agent || {};
  const agentId = asText(agent.agent_id);
  const name = asText(agent.agent_name)?.trim();
  const version = asText(agent.agent_version);
  const framework = asText(agent.framework);
  const runs = RUN_FIELDS.filter(([key]) => asText(agent[key]));
  const texts = TEXT_FIELDS.filter(([key]) => asText(agent[key]));
  const identity = [
    name && version
      ? `${name} (version ${version})`
      : name || (version && `Version ${version}`),
    framework,
  ]
    .filter(Boolean)
    .join(" · ");
  if (!agentId && !identity && runs.length === 0 && texts.length === 0) {
    return null;
  }
  const stepSource = asText(agent.step_source);

  return (
    <DetailSection title="Agent">
      <Box>
        {(identity || agentId) && (
          <DetailRow label="Agent">
            <Stack
              direction="row"
              spacing={1}
              useFlexGap
              flexWrap="wrap"
              alignItems="center"
              sx={{ "& .MuiButton-root": { minHeight: { xs: 44, sm: 32 } } }}
            >
              {identity && <Box component="span">{identity}</Box>}
              {agentId && <CopyReference value={agentId} noun="agent" />}
            </Stack>
          </DetailRow>
        )}
        {runs.map(([key, label]) => (
          <DetailRow key={key} label={label}>
            <Stack direction="row" spacing={1} alignItems="center">
              <RunLink runId={asText(agent[key])} label="Open run" />
              <CopyReference
                value={asText(agent[key])}
                noun={label.toLowerCase()}
              />
            </Stack>
          </DetailRow>
        ))}
        {texts.map(([key, label]) => (
          <DetailRow key={key} label={label}>
            {key === "task_id" ? (
              <CopyReference value={asText(agent[key])} noun="task" />
            ) : (
              asText(agent[key])
            )}
            {key === "step" && stepSource ? ` (${stepSource})` : ""}
          </DetailRow>
        ))}
      </Box>
    </DetailSection>
  );
}

RequestAgentSection.propTypes = { log: PropTypes.object.isRequired };
