import PropTypes from "prop-types";
import { cloneElement, useState } from "react";
import { Box, Skeleton, Stack, Typography } from "@mui/material";
import PageHeader from "src/components/page-header";
import { useAgentVersion } from "src/api/agents/agentDetail";
import SectionCard from "../components/SectionCard";
import { PlanRow } from "./planParts";

const CHANNELS = { chat: "Chat", voice: "Voice" };
// An agent's own type, as its version stores it.
const AGENT_CHANNELS = { text: "Chat", voice: "Voice" };

const loadingBar = <Skeleton width={160} height={16} />;

/* The agent a build was started from, by the version it pins. */
function useBuildAgent(agent) {
  const query = useAgentVersion(agent?.definitionId, agent?.versionId);
  if (!agent) return null;
  if (query.isLoading) return { name: loadingBar, channel: loadingBar };
  if (query.isError || !query.data)
    return { name: "Couldn't load this agent.", failed: true };
  const { label, config } = query.data;
  return {
    name: config.agent_name ? `${config.agent_name} · ${label}` : label,
    channel: AGENT_CHANNELS[config.agent_type],
  };
}

/* The page before the builder runs: the brief and the files to approve. A
   design build drafts its design after the sources are approved; a build from
   an agent starts building. */
export default function SourceReviewDesign({
  requirements,
  modality,
  review,
  designBuild = true,
  agent = null,
}) {
  const [actionsEl, setActionsEl] = useState(null);
  const buildAgent = useBuildAgent(designBuild ? null : agent);
  const rows = designBuild
    ? [
        ["Description", requirements || "None"],
        ["Channel", CHANNELS[modality] || CHANNELS.chat],
        ["Agent", "None yet. Connect one after you save."],
      ]
    : [
        ["Description", requirements],
        ["Channel", buildAgent?.channel],
        ["Agent", buildAgent?.name, buildAgent?.failed],
      ].filter(([, value]) => value);
  return (
    <Box>
      <PageHeader
        title="Review the sources"
        description={
          designBuild
            ? "Nothing is designed until you approve the sources. Then the builder drafts the design for you to review."
            : "Nothing is built until you approve the sources."
        }
        actions={<Box ref={setActionsEl} sx={{ display: "flex" }} />}
        sx={{ mb: 0 }}
      />

      {rows.length > 0 && (
        <SectionCard title="Brief" sx={{ mt: 2 }}>
          <Box sx={{ py: 0.5 }}>
            {rows.map(([label, value, quiet]) => (
              <Stack key={label} direction="row" sx={{ px: 1.5, py: 0.75 }}>
                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.tertiary",
                    width: 120,
                    flexShrink: 0,
                  }}
                >
                  {label}
                </Typography>
                <Typography
                  component="div"
                  sx={{
                    typography: "s1",
                    color: quiet ? "text.secondary" : "text.primary",
                    flex: 1,
                    minWidth: 0,
                    whiteSpace: "pre-wrap",
                  }}
                >
                  {value}
                </Typography>
              </Stack>
            ))}
          </Box>
        </SectionCard>
      )}

      <Stack spacing={3} sx={{ mt: 3 }}>
        <PlanRow label="Sources" count="">
          <Box sx={{ py: 1.5 }}>
            {actionsEl && cloneElement(review, { actionsEl })}
          </Box>
        </PlanRow>
        {designBuild && (
          <PlanRow label="Design" count="">
            <Typography
              sx={{ typography: "s1", color: "text.tertiary", py: 1.25 }}
            >
              After you approve the sources, the builder drafts the records,
              tools, rules and people. Nothing is built until you approve the
              design.
            </Typography>
          </PlanRow>
        )}
      </Stack>
    </Box>
  );
}

SourceReviewDesign.propTypes = {
  requirements: PropTypes.string,
  modality: PropTypes.string,
  review: PropTypes.element.isRequired,
  // False for a build started from an agent: no design step follows.
  designBuild: PropTypes.bool,
  // The agent version an agent build pins, from the job's metadata.
  agent: PropTypes.shape({
    definitionId: PropTypes.string,
    versionId: PropTypes.string,
  }),
};
