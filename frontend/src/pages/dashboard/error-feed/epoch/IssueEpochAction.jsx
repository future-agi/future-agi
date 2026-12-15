import PropTypes from "prop-types";
import { useState } from "react";
import { Button } from "@mui/material";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { useIssueEpoch } from "src/api/errorFeed/epochFromIssue";
import { useLinkedEnvironments } from "src/api/simulate-environments/evidenceReview";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import LinkProjectModal from "src/sections/simulate/environments/evidence/LinkProjectModal";
import RetryButton from "src/sections/simulate/environments/workspace/improvements/RetryButton";
import ShipButton from "src/sections/simulate/environments/workspace/improvements/ShipButton";

import IssueContinueButton from "./IssueContinueButton";

import { epochHref, primaryAction } from "./issueEpochView";

// The issue header's one main action for its epoch: Link agent when the project
// has no linked agent yet, else Run Epoch, the drawer's next step, the epoch's
// page, or what the epoch page itself would do next (ship, retry).
export default function IssueEpochAction({
  clusterId,
  projectId,
  onOpenDrawer,
}) {
  const [linking, setLinking] = useState(false);
  const { allowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const { status, known } = useIssueEpoch({ clusterId, projectId });
  const linked = useLinkedEnvironments(projectId, {
    enabled: allowed && known && !status && Boolean(projectId),
  });
  // Never offer Run Epoch over a job the page couldn't read, or with no project.
  if (!allowed || !known || !projectId) return null;
  const action = primaryAction(status);
  const fix = status?.epoch;
  if (action.kind === "ship") return <ShipButton fix={fix} />;
  if (action.kind === "continue")
    return <IssueContinueButton fix={fix} label={action.label} />;
  if (action.kind === "retry") return <RetryButton fix={fix} />;
  if (action.kind === "view") {
    return (
      <Button
        size="small"
        variant="contained"
        color="primary"
        component={RouterLink}
        href={epochHref(fix)}
        endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
      >
        {action.label}
      </Button>
    );
  }
  const unlinked =
    !status && linked.isSuccess && (linked.data?.length ?? 0) === 0;
  if (unlinked) {
    return (
      <>
        <Button
          size="small"
          variant="contained"
          color="primary"
          startIcon={
            <Iconify icon="solar:link-minimalistic-2-linear" width={14} />
          }
          onClick={() => setLinking(true)}
          data-testid="issue-link-agent"
        >
          Link agent
        </Button>
        {linking && (
          <LinkProjectModal
            projectId={projectId}
            onClose={() => setLinking(false)}
            onLinked={() => {
              setLinking(false);
              onOpenDrawer();
            }}
          />
        )}
      </>
    );
  }
  return (
    <Button
      size="small"
      variant="contained"
      color="primary"
      startIcon={<Iconify icon="solar:magic-stick-3-linear" width={14} />}
      onClick={onOpenDrawer}
      data-testid="issue-run-epoch"
    >
      {action.label}
    </Button>
  );
}

IssueEpochAction.propTypes = {
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  onOpenDrawer: PropTypes.func.isRequired,
};
