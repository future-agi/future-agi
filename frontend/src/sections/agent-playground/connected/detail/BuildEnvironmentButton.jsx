import PropTypes from "prop-types";
import React, { useState } from "react";
import { Button } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import BuildEnvironmentDialog from "./BuildEnvironmentDialog";

const UNLINKED_REASON =
  "Link a tracing project first: pick the one it sends to, or create one. It does not need traces yet.";

export default function BuildEnvironmentButton({
  agent,
  canEdit,
  primary = false,
}) {
  const [open, setOpen] = useState(false);
  const lacksTracingProject = Boolean(
    agent && agent.source !== "phone" && !agent.observeProject,
  );
  const reason =
    agent && !canEdit
      ? "You don't have permission to build an environment."
      : lacksTracingProject
        ? UNLINKED_REASON
        : "";
  const button = (
    <Button
      size="small"
      variant={primary ? "contained" : "outlined"}
      color={primary ? "primary" : "inherit"}
      disabled={!agent || !!reason}
      onClick={() => setOpen(true)}
    >
      Build environment
    </Button>
  );
  return (
    <>
      {reason ? (
        <CustomTooltip show title={reason} size="small" arrow>
          <span tabIndex={0} aria-label={reason}>
            {button}
          </span>
        </CustomTooltip>
      ) : (
        button
      )}
      {open && agent && (
        <BuildEnvironmentDialog
          agent={agent}
          open
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}

BuildEnvironmentButton.propTypes = {
  agent: PropTypes.object,
  canEdit: PropTypes.bool,
  primary: PropTypes.bool,
};
