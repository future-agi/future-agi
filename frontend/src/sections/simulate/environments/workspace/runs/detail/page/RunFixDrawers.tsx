import type { ComponentProps, ComponentType } from "react";

import LaunchFixDialog from "../../../improvements/LaunchFixDialog";
import CodingAgentBriefDrawer from "../fixmyagent/CodingAgentBriefDrawer";
import FixMyAgentDrawerJs from "../fixmyagent/FixMyAgentDrawer";
import type { RunIdentity, RunPageEnv, RunStats } from "./runPage.types";
import type { RunFix } from "./useRunFix";

// Its `evalsUpdatedAt = null` default reads as the type `null` from here.
const FixMyAgentDrawer = FixMyAgentDrawerJs as unknown as ComponentType<
  Omit<ComponentProps<typeof FixMyAgentDrawerJs>, "evalsUpdatedAt"> & {
    evalsUpdatedAt: string | null;
  }
>;

interface RunFixDrawersProps {
  fix: RunFix;
  env: RunPageEnv;
  backed: boolean;
  executionId: string;
  identity: RunIdentity | null;
  stats: RunStats;
  onOpenCallsWith: (filters: { callExecutionId: string[] }) => void;
}

/** What the header's fix buttons and the Insights tab open. */
export default function RunFixDrawers({
  fix,
  env,
  backed,
  executionId,
  identity,
  stats,
  onOpenCallsWith,
}: RunFixDrawersProps) {
  return (
    <>
      <FixMyAgentDrawer
        open={fix.debugging}
        onClose={fix.closeDebug}
        envId={backed ? env?.id : null}
        executionId={executionId}
        canRegrade={identity?.executionStatus === "completed"}
        stats={stats}
        blockedReason={fix.ruleBlocked}
        diagnosisOnly={fix.diagnosisOnly}
        evalsUpdatedAt={identity?.evalsUpdatedAt ?? null}
        onLaunch={fix.launchFromDiagnosis}
        onViewCalls={(callExecutionIds: string[]) => {
          fix.closeDebug();
          onOpenCallsWith({ callExecutionId: callExecutionIds });
        }}
      />

      {fix.canOfferCodingAgent && (
        <CodingAgentBriefDrawer
          open={fix.briefOpen}
          onClose={fix.closeBrief}
          sourceRunId={executionId}
        />
      )}

      {fix.fixAllowed && (
        <LaunchFixDialog
          open={fix.fixLaunching}
          onClose={fix.closeLaunch}
          envId={env.id}
          sourceRunId={executionId}
          initialTargets={fix.fixTargets?.keys}
          initialNote={fix.fixTargets?.note}
          diagnosisUnavailable={fix.diagnosisUnavailable}
        />
      )}
    </>
  );
}
