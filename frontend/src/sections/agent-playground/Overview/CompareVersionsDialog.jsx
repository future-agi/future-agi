import React from "react";
import PropTypes from "prop-types";
import { DialogContent, DialogTitle, Typography } from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import useVersionDiff from "../hooks/useVersionDiff";
import VersionDiffTabs from "../components/VersionDiffTabs";
import { buildAgentDefinitionFileName } from "../utils/saveAgentDiff";

/** Read-only diff of a version against the version it was created from. */
export default function CompareVersionsDialog({
  open,
  onClose,
  graphId,
  agentName,
  version,
}) {
  const baseNumber = version?.base_version?.version_number;
  const { state, diff, retry } = useVersionDiff({
    graphId,
    headVersionId: version?.id,
    baseVersion: version?.base_version?.id ?? null,
    enabled: open && !!version,
  });

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth="lg"
      fullWidth
      data-testid="compare-versions-dialog"
    >
      <DialogTitle>
        <Typography typography="m1" component="span">
          Compare Version {version?.version_number} with Version {baseNumber}
        </Typography>
      </DialogTitle>
      <DialogContent>
        {open ? (
          <VersionDiffTabs
            state={state}
            diff={diff}
            fileName={buildAgentDefinitionFileName(agentName)}
            onRetry={retry}
            modifiedTitle={`Version ${version?.version_number ?? ""}`}
          />
        ) : null}
      </DialogContent>
    </ClosableDialog>
  );
}

CompareVersionsDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  graphId: PropTypes.string,
  agentName: PropTypes.string,
  version: PropTypes.shape({
    id: PropTypes.string,
    version_number: PropTypes.number,
    base_version: PropTypes.shape({
      id: PropTypes.string,
      version_number: PropTypes.number,
    }),
  }),
};
