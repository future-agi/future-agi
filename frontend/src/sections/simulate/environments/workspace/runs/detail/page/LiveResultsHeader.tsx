import type { ComponentType, ReactNode } from "react";
import { Alert } from "@mui/material";

import ReliabilityHeadline from "../ReliabilityHeadline";
import RunResultsHeaderJs from "../live/RunResultsHeader";
import { RunShareButton as RunShareButtonJs } from "../live/RunShareDialog";
import type { RunIdentity, RunPageEnv } from "./runPage.types";
import type { useMatchedLiveRun } from "./useMatchedLiveRun";
import type { useResultsReliability } from "./useResultsReliability";

type LiveRun = ReturnType<typeof useMatchedLiveRun>;
type Reliability = ReturnType<typeof useResultsReliability>;

// Their `= null` defaults read as the type `null` from here.
const RunResultsHeader = RunResultsHeaderJs as unknown as ComponentType<{
  executionId: string;
  run: LiveRun["matchedLiveRun"];
  trials: LiveRun["matchedLiveTrials"];
  envName?: string;
  onBack: () => void;
  reliability: Reliability["runReliability"];
  reliabilityPending: boolean;
  reliabilitySlot: ReactNode;
  shareSlot: ReactNode;
  actions?: ReactNode;
}>;
const RunShareButton = RunShareButtonJs as unknown as ComponentType<{
  executionId: string;
  runStatus?: string;
  runLabel: string | null;
  iconOnly: boolean;
}>;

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
