import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";
import { VersionBadge } from "../versions/VersionBadge";
import { agentDiffersHint, agentDiffersTag } from "../workspace.constants";

// Marks a run whose agent is not the one its environment version was built with.
export default function AgentDiffersTag({ agentVersion, environmentVersion }) {
  return (
    <Tooltip
      title={agentDiffersHint(agentVersion?.label, environmentVersion?.label)}
      arrow
    >
      <Box component="span" sx={{ display: "inline-flex" }}>
        <VersionBadge
          label={agentDiffersTag(
            agentVersion?.label,
            environmentVersion?.label,
          )}
          role="warning"
        />
      </Box>
    </Tooltip>
  );
}

AgentDiffersTag.propTypes = {
  agentVersion: PropTypes.shape({ label: PropTypes.string }),
  environmentVersion: PropTypes.shape({ label: PropTypes.string }),
};
