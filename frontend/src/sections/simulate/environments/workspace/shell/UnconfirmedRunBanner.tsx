import { Box } from "@mui/material";

import RunSubmitOutcomeBanner from "../run/RunSubmitOutcomeBanner";
import type { RunSubmission } from "./useRunSubmission";

export default function UnconfirmedRunBanner({
  submission,
  onOpenRunsTab,
}: {
  submission: RunSubmission;
  onOpenRunsTab: () => void;
}) {
  return (
    <Box sx={{ px: 2, pt: 1.5 }}>
      <RunSubmitOutcomeBanner
        unconfirmedSubmission={submission.unconfirmedSubmission}
        findingSubmittedRun={submission.findPendingForCurrent}
        findSubmittedRunError={submission.findErrorForCurrent}
        onFindSubmittedRun={submission.dispatchFindSubmittedRun}
        onOpenRunsTab={onOpenRunsTab}
      />
    </Box>
  );
}
