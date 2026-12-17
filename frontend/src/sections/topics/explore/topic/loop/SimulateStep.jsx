import React, { lazy, Suspense, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Alert, Stack, Typography } from "@mui/material";
import { useLinkedEnvironments } from "src/api/simulate-environments/evidenceReview";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useTopicSessions } from "../../api/topicSessionsApi";
import { metric } from "../../exploreModel";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import { LoopStep } from "./LoopParts";
import { GoalBullet } from "./LoopVisuals";

// Step 3, Simulate fix (topic.js:431-452, 565-656): the topic's failing
// cases go to Simulate, where an environment replays them against the
// agent with the fix. Topics shows what goes and where it lands; the run
// and its result live in Simulate, so the step is never marked done here.

const ObserveHandoff = lazy(
  () => import("src/sections/simulate/environments/evidence/ObserveHandoff"),
);

// The cases a hand-off carries, as Simulate's Add scenarios takes them.
export const SIMULATE_CAP = 50;
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
const FAILED = new Set([
  "escalated",
  "unresolved",
  "abandoned",
  "partially_resolved",
  "partial",
]);
// An environment takes the cases as the Simulate hand-off reads it: built,
// or with no status. One still building or stopped does not.
const READY_ENVIRONMENT = new Set(["completed", "ready"]);
const takesCases = (env) => !env.status || READY_ENVIRONMENT.has(env.status);

/** The failing cases' unit ids, each once, at most 50. */
export function failingIds(rows) {
  const ids = new Set();
  for (const row of rows ?? []) {
    if (!FAILED.has(row.outcome) || !UUID.test(row.unit_id)) continue;
    ids.add(row.unit_id);
    if (ids.size === SIMULATE_CAP) break;
  }
  return [...ids];
}

export default function SimulateStep({
  n,
  projectId,
  topic,
  window,
  unit,
  units,
  now,
  goal,
  basic = false,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const tile = useRef(null);
  const [handoff, setHandoff] = useState(null);
  const cases = useTopicSessions(projectId, topic.id, {
    ...window,
    kind: "ended_badly",
    page_size: SIMULATE_CAP,
    enabled: open,
  });
  // Read while the drawer is open, so it can say before the hand-off that
  // nothing can take the cases yet, and the hand-off reads the same list.
  const environments = useLinkedEnvironments(projectId, { enabled: open });
  const noEnvironment =
    environments.isSuccess && !(environments.data ?? []).some(takesCases);
  const ids = failingIds(cases.data?.rows);
  const ready = !cases.isLoading && !cases.isError;
  const confirm = () => {
    if (!ids.length) return;
    setHandoff(ids);
    onClose();
  };
  const rows = [
    {
      label: "Runs",
      value: ready
        ? `${formatCount(ids.length)} ${units.many} from this topic that ended badly`
        : "–",
    },
    { label: "Against", value: "Your agent, in a Simulate environment" },
    ...(!basic && Number.isFinite(now)
      ? [{ label: "Now", value: `${metric(now, "pct")} resolved` }]
      : []),
    { label: "Lands in", value: "Simulate › Runs, next to its scenarios" },
  ];

  return (
    <>
      <LoopStep
        ref={tile}
        n={n}
        title="Simulate fix"
        meta={`Up to ${formatCount(SIMULATE_CAP)} runs`}
        tip={`Replays up to ${formatCount(SIMULATE_CAP)} of this topic's failing ${units.many} in Simulate. Lands in Simulate › Runs.`}
        onClick={onOpen}
        flash={flash}
      />
      {open && (
        <ConfirmStepDrawer
          open
          onClose={onClose}
          title="Simulate fix"
          subtitle={topic.name}
          projectId={projectId}
          visual={
            !basic && Number.isFinite(now) ? (
              <GoalBullet now={now} goal={goal} />
            ) : null
          }
          rows={rows}
          loading={cases.isLoading}
          loadError={cases.isError ? "Could not load cases." : null}
          onRetry={() => cases.refetch()}
          notice={
            ready && !ids.length ? "No failing cases in this window." : null
          }
          confirmLabel="Choose environment"
          confirmTip="Opens the environments that can replay these cases."
          confirmDisabled={!ids.length}
          onConfirm={confirm}
        >
          <Stack spacing={1.5}>
            <Typography variant="s1" color="text.secondary">
              Choose an environment to create scenarios from these
              conversations, then run them with your fix. Exact playback needs
              recorded tool responses and a replay engine.
            </Typography>
            {noEnvironment && (
              <Alert severity="info" data-testid="simulate-no-environment">
                No environment can take this project yet. The next step shows
                what to set up.
              </Alert>
            )}
          </Stack>
        </ConfirmStepDrawer>
      )}
      {handoff && (
        <Suspense fallback={null}>
          <ObserveHandoff
            anchorEl={tile.current}
            projectId={projectId}
            kind={unit === "sessions" ? "session" : "trace"}
            ids={handoff}
            onClose={() => setHandoff(null)}
          />
        </Suspense>
      )}
    </>
  );
}

SimulateStep.propTypes = {
  n: PropTypes.number.isRequired,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  window: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  now: PropTypes.number,
  goal: PropTypes.number,
  basic: PropTypes.bool,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
