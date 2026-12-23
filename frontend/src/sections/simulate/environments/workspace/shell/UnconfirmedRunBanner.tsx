import type { ComponentProps, ComponentType } from "react";
import { Box } from "@mui/material";

import RunSubmitOutcomeBannerJs from "../run/RunSubmitOutcomeBanner";
import type { RunSubmission } from "./useRunSubmission";

// Its `= null` defaults read as the type `null` from here.
const RunSubmitOutcomeBanner =
  RunSubmitOutcomeBannerJs as unknown as ComponentType<
    Omit<
      ComponentProps<typeof RunSubmitOutcomeBannerJs>,
      "unconfirmedSubmission" | "findSubmittedRunError"
    > & {
      unconfirmedSubmission: RunSubmission["unconfirmedSubmission"];
      findSubmittedRunError: RunSubmission["findErrorForCurrent"];
    }
  >;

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
