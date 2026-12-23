import type { ComponentProps, ComponentType } from "react";

import type { mapCallRow } from "src/api/simulate-environments/runCalls";
import CallDrawerJs from "../CallDrawer";
import { trialsOf } from "../trialsOf";
import type { RunIdentity, RunStats } from "./runPage.types";

type CallRow = ReturnType<typeof mapCallRow>;

/** What `useOpenCallParam` returns. */
interface OpenCallParam {
  openCall: { task: CallRow; source: string; page: number | null } | null;
  showCall: (call: OpenCallParam["openCall"]) => void;
  openById: (id: string) => void;
  openingId: string | null;
}

/** What `useCallListNavigation` returns. */
interface CallNavigation {
  rows: CallRow[];
  openRow: CallRow | null;
  hasPrev: boolean;
  hasNext: boolean;
  onPrev: () => void;
  onNext: () => void;
}

// Its `= null` defaults read as the type `null` from here.
const CallDrawer = CallDrawerJs as unknown as ComponentType<
  Omit<
    ComponentProps<typeof CallDrawerJs>,
    "executionId" | "trials" | "openingId"
  > & {
    executionId: string | null;
    trials: ReturnType<typeof trialsOf>;
    openingId: string | null;
  }
>;

/** The open call, stepping through the rows the table shows. */
export default function RunCallDrawer({
  executionId,
  backed,
  identity,
  stats,
  live,
  reviewable,
  openCallParam,
  callNav,
}: {
  executionId: string;
  backed: boolean;
  // Absent until the run loads.
  identity?: RunIdentity | null;
  stats: Pick<RunStats, "agentType">;
  live: boolean;
  reviewable: boolean;
  openCallParam: OpenCallParam;
  callNav: CallNavigation;
}) {
  const { openCall, showCall, openById, openingId } = openCallParam;
  const openTask = callNav.openRow ?? openCall?.task ?? null;

  return (
    <CallDrawer
      task={openTask}
      reviewable={reviewable}
      trials={trialsOf(callNav.rows, openTask)}
      onPickTrial={(id: string) => {
        const row = callNav.rows.find((one) => one.id === id);
        // A trial that isn't a loaded row (a scenario row lists them all)
        // opens by id.
        if (!row) {
          openById(id);
          return;
        }
        showCall({
          task: row,
          source: openCall?.source ?? "table",
          page: openCall?.page ?? null,
        });
      }}
      onOpenTrial={openById}
      openingId={openingId}
      executionId={backed ? executionId : null}
      agentType={stats.agentType}
      runLive={live}
      runCompletedAt={identity?.completedAt}
      onClose={() => showCall(null)}
      hasPrev={callNav.hasPrev}
      hasNext={callNav.hasNext}
      onPrev={callNav.onPrev}
      onNext={callNav.onNext}
    />
  );
}
