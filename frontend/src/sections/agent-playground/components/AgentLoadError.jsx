import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import EmptyState from "src/sections/common/ux/EmptyState";
import { PLAYGROUND_AGENTS_PATH } from "../agentsTabs";

/**
 * What the playground shows when the agent, or the version its address names,
 * could not be read. The server answers 404 for a deleted one and for one of a
 * workspace the person cannot open, so both read the same.
 */
export default function AgentLoadError({ agentId, error, version, onRetry }) {
  const thing = version ? "version" : "agent";
  const unavailable = [403, 404].includes(
    error?.statusCode ?? error?.response?.status,
  );
  const back = { label: "Back to agents", href: PLAYGROUND_AGENTS_PATH };
  const first =
    unavailable && version
      ? {
          label: "Open the current version",
          href: `${PLAYGROUND_AGENTS_PATH}/${agentId}/build`,
        }
      : !unavailable && { label: "Try again", onClick: onRetry };
  const reason = version
    ? "It was deleted, or the link is wrong. The agent itself is still here."
    : "It was deleted, or it isn't shared with you in this workspace. Check the link and your workspace, or ask for access.";

  return (
    <Box
      role="alert"
      sx={{
        flex: 1,
        minHeight: "60vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={
          unavailable
            ? `${version ? "Version" : "Agent"} not found`
            : `Couldn't load this ${thing}`
        }
        body={unavailable ? reason : "Try again, or go back to your agents."}
        actions={first ? [first, back] : [back]}
      />
    </Box>
  );
}

AgentLoadError.propTypes = {
  agentId: PropTypes.string,
  error: PropTypes.object,
  // The version in the address could not be read; its agent could.
  version: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};
