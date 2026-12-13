import PropTypes from "prop-types";
import React, { useState } from "react";
import { Button } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import BuildEnvironmentDialog from "./BuildEnvironmentDialog";

export default function BuildEnvironmentButton({
  agent,
  canEdit,
  primary = false,
}) {
  const [open, setOpen] = useState(false);
  const readingReason =
    agent?.initialCheckStep === "reading"
      ? "This agent is still being read. Wait for reading to finish before building an environment."
      : agent?.initialCheckStep
        ? "This agent is still being checked. Wait for the check to finish before building an environment."
        : "";
  const reason =
    agent && !canEdit
      ? "You don't have permission to build an environment."
      : readingReason;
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
