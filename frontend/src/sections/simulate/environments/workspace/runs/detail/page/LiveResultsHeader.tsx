import type { ReactNode } from "react";
import { Alert } from "@mui/material";

import RunMarkTag from "../../RunMarkTag";
import ReliabilityHeadline from "../ReliabilityHeadline";
import RunResultsHeader from "../live/RunResultsHeader";
import { RunShareButton } from "../live/RunShareDialog";
import type { RunIdentity, RunPageEnv } from "./runPage.types";
import type { useMatchedLiveRun } from "./useMatchedLiveRun";
import type { useResultsReliability } from "./useResultsReliability";

type LiveRun = ReturnType<typeof useMatchedLiveRun>;
type Reliability = ReturnType<typeof useResultsReliability>;

/** The header of a finished run that has a live run to read its results from. */
export default function LiveResultsHeader({
  env,
  executionId,
  identity,
  live,
  matchedLiveRun,
  matchedLiveTrials,
  reliability,
  onBack,
  actions,
}: {
  env?: RunPageEnv;
  executionId: string;
  // Absent until the run loads.
  identity?: RunIdentity | null;
  live: boolean;
  matchedLiveRun: LiveRun["matchedLiveRun"];
  matchedLiveTrials: LiveRun["matchedLiveTrials"];
  reliability: Reliability;
  onBack: () => void;
  actions?: ReactNode;
}) {
  return (
    <>
      <RunResultsHeader
        key={executionId}
        executionId={executionId}
        run={matchedLiveRun}
        trials={matchedLiveTrials}
        envName={env?.name}
        onBack={onBack}
        reliability={reliability.runReliability}
        reliabilityPending={reliability.runReliabilityPending}
        markSlot={<RunMarkTag mark={identity?.mark} />}
        reliabilitySlot={
          <ReliabilityHeadline
            executionId={executionId}
            enabled={!!identity && !live}
            compact
          />
        }
        shareSlot={
          <RunShareButton
            executionId={executionId}
            runStatus={matchedLiveRun?.status}
            runLabel={
              [
                Number.isFinite(matchedLiveRun?.ordinal)
                  ? `Run ${matchedLiveRun.ordinal}`
                  : null,
                env?.name || null,
              ]
                .filter(Boolean)
                .join(" · ") || null
            }
            iconOnly
          />
        }
        actions={actions}
      />
      {identity?.buildNotice && (
        <Alert
          severity="warning"
          sx={{ mx: 2, mt: 1.5 }}
          data-testid="run-build-notice"
        >
          {identity.buildNotice}
        </Alert>
      )}
    </>
  );
}
