import React from "react";
import PropTypes from "prop-types";
import Link from "@mui/material/Link";
import { Link as RouterLink } from "react-router-dom";

import { useHostedAgentForDeployment } from "src/sections/omega/agents/api/queries";
import { AGENT_SOURCE, agentPath } from "src/sections/omega/agents/lib/links";

/**
 * "Agent: <agent> · <environment>", a link to that hosted agent's record, when
 * the agent registry has an environment pointing at this deployment. Nothing
 * otherwise (no match, loading, or the registry unavailable).
 */
export default function AgentCrossLink({ deploymentId }) {
  const match = useHostedAgentForDeployment(deploymentId);
  if (!match) return null;
  return (
    <Link
      component={RouterLink}
      to={agentPath(AGENT_SOURCE.hosted, match.agent.id)}
      typography="s2"
      underline="hover"
      sx={{ alignSelf: "flex-start", overflowWrap: "anywhere" }}
    >
      {`Agent: ${match.agent.name} · ${match.environment.name}`}
    </Link>
  );
}

AgentCrossLink.propTypes = { deploymentId: PropTypes.string };
