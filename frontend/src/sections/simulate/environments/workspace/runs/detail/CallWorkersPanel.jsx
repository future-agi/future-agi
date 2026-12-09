import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { Skeleton, Stack, Typography } from "@mui/material";
import { keyframes } from "@mui/material/styles";
import {
  useCallWorkers,
  useTrialRoutes,
} from "src/api/simulate-environments/runDetail";
import { fDateTime } from "src/utils/format-time";
import { CALL_WORKERS_COPY as C } from "./callTraces.constants";
import { PlacedChecks, WorkerChecks } from "./CallWorkersChecks";
import CompareSequence from "./participants/CompareSequence";
import ParticipantsHeader from "./participants/ParticipantsHeader";
import { GUT, ROW } from "./participants/compareLayout";
import SequenceDiagram from "./participants/SequenceDiagram";
import {
  participantsFromRecord,
  recordStart,
  recordingSeconds,
} from "./participants/participantsFromRecord";
import { sequenceOf } from "./participants/sequenceOf";
import TrialRoutes from "./participants/TrialRoutes";
import { STEP_PARAM, linkedStepKey } from "./participants/stepLink";

const NO_TRACES = [];

const easeIn = keyframes`
  from { opacity: 0; }
  to { opacity: 1; }
`;

/* While the record is read: lane heads and hand-off rows as bars. */
function ParticipantsLoading() {
  const bar = { bgcolor: "divider" };
  return (
    <Stack aria-busy="true" aria-label="Loading participants" sx={{ p: 1.5 }}>
      <Stack direction="row" spacing={1.5} sx={{ pl: `${GUT}px`, mb: 1 }}>
        {[0, 1, 2].map((i) => (
          <Skeleton
            key={i}
            variant="rounded"
            width={110}
            height={40}
            sx={bar}
          />
        ))}
      </Stack>
      {[38, 62, 24, 50, 70].map((w) => (
        <Stack key={w} direction="row" alignItems="center" sx={{ height: ROW }}>
          <Skeleton variant="rounded" width={36} height={10} sx={bar} />
          <Skeleton
            variant="rounded"
            width={`${w}%`}
            height={4}
            sx={{ ...bar, ml: `${GUT - 36}px` }}
          />
        </Stack>
      ))}
    </Stack>
  );
}

export default function CallWorkersPanel({
  callExecutionId,
  callStatus = null,
  callerName = null,
  callStartedAt = null,
  onOpenTrace,
  traceIds = NO_TRACES,
  onShowInTranscript,
  attempt = null,
  testExecutionId = null,
  scenarioKey = null,
  onOpenTrial,
}) {
  // The open trial and another trial of the scenario, by number, side by side; the server lines them up.
  const [compare, setCompare] = useState(null);
  const compared = useTrialRoutes(
    compare ? testExecutionId : null,
    scenarioKey,
    true,
    compare,
  );
  const { data, isError } = useCallWorkers(
    callExecutionId,
    callStatus,
    attempt,
  );
  // The picked step by its API key, so a record read again with a step added before it keeps the same step.
  const [selectedKey, setSelectedKey] = useState(null);
  const seq = useMemo(
    () =>
      data?.state === "recorded"
        ? sequenceOf(participantsFromRecord(data), { callerName })
        : null,
    [data, callerName],
  );
  const selected = seq?.steps.find((one) => one.key === selectedKey)?.n ?? null;
  const setSelected = (n) =>
    setSelectedKey(seq?.steps.find((one) => one.n === n)?.key ?? null);
  const comparison = compared.data?.comparison ? compared.data : null;
  // A link to a step names the API's own step key. It opens that step once per call, so a refetch keeps the user's pick.
  const linkedFor = useRef(null);
  useEffect(() => {
    // A step key belongs to one record: a link names the latest attempt's, never an earlier one's.
    if (!seq || attempt || linkedFor.current === callExecutionId) return;
    linkedFor.current = callExecutionId;
    const key = linkedStepKey();
    const step = key && seq.steps.find((one) => String(one.key) === key);
    if (step) setSelectedKey(step.key);
  }, [seq, callExecutionId, attempt]);
  // An earlier attempt with no hand-off: the server answers 204, never a pending read, so there is nothing to wait for.
  if (data === null && attempt)
    return (
      <Typography sx={{ p: 2, typography: "s1", color: "text.secondary" }}>
        {C.noHandOffInAttempt}
      </Typography>
    );
  // A failed refetch keeps the tree it has. A call known to have no record never gets here: the drawers drop the tab.
  if (!data)
    return isError ? (
      <Typography sx={{ p: 2, typography: "s1", color: "error.main" }}>
        {C.error}
      </Typography>
    ) : (
      <ParticipantsLoading />
    );
  // Why there is no record yet: still being collected, the read failed, or an earlier attempt was kept before records were.
  if (data.state !== "recorded")
    return (
      <Typography sx={{ p: 2, typography: "s1", color: "text.secondary" }}>
        {C.states[data.state]}
      </Typography>
    );

  const workers = Object.fromEntries(
    data.workers.map((one) => [one.worker_id, one]),
  );
  // Not seen: the server sends no coordinator, and the timeline says Unknown.
  const coordinator = data.coordinator ? data.coordinator.name : C.unknown;
  const names = {
    coordinator,
    ofStep: (step) => workers[step.worker_id]?.name ?? C.unknown,
    ofWorker: (id) => (id ? workers[id]?.name ?? C.unknown : coordinator),
    workerOf: (id) => workers[id],
  };
  const handOffs = data.counts.hand_offs;
  const linkOf = (step) => {
    const url = new URL(window.location.href);
    url.searchParams.set(STEP_PARAM, String(step.key));
    return url.toString();
  };
  const showInTranscript = onShowInTranscript
    ? ({ turn, at }) =>
        onShowInTranscript({
          turn,
          at: recordingSeconds(at, recordStart(data), callStartedAt),
        })
    : undefined;
  const named = (test) =>
    data.workers
      .filter(test)
      .map((one) => one.name)
      .join(", ");
  const notObserved = named((one) => !one.observed && one.state !== "unknown");
  const unknown = named((one) => one.state === "unknown");
  const noEnd = named((one) => one.state === "observed_no_end");
  const pastDeadline = named((one) => one.past_deadline);
  const bypassed = named((one) => one.channel_bypassed);
  const cutShort = data.workers
    .filter((one) => one.cut_short)
    .map((one) => `${one.name} (${C.cutShort[one.state]})`)
    .join(", ");
  const notDeclared = named((one) => one.undeclared);
  // A cut-short worker's cleanup, as the API computed it when served; an old record has none.
  const cleanups = data.workers
    .filter((one) => one.cleanup && C.cleanup[one.cleanup.status])
    .map((one) => {
      const copy = C.cleanup[one.cleanup.status];
      return {
        id: one.worker_id,
        text: C.workerCleanup(
          one.name,
          typeof copy === "function"
            ? copy(one.cleanup.at ? fDateTime(one.cleanup.at) : "")
            : copy,
        ),
      };
    });

  return (
    <Stack
      spacing={1.25}
      sx={{
        p: 1.5,
        // Each call's record eases in, so a switch between trials reads as a change; the trials table holds still.
        "& > :not([data-trial-routes])": {
          animation: `${easeIn} 200ms ease-out`,
          "@media (prefers-reduced-motion: reduce)": { animation: "none" },
        },
      }}
    >
      <ParticipantsHeader
        summary={handOffs ? C.handOffSummary(data.counts) : null}
        notes={[
          data.spans_received === false &&
            data.collection !== "no_evidence" &&
            data.collection !== "partial" &&
            data.collection !== "unavailable" &&
            C.sandboxOnly,
          data.workers.length && C.supportedBoundary,
          data.workers.length && data.beyond_boundary && C.beyondBoundary,
        ].filter(Boolean)}
        seq={seq}
        onPick={setSelected}
      />
      {/* The scenario's trials as they ran last: an earlier attempt has no place among them. */}
      {!attempt && testExecutionId && scenarioKey ? (
        <TrialRoutes
          testExecutionId={testExecutionId}
          scenarioKey={scenarioKey}
          currentId={callExecutionId}
          onCompare={(_id, a, b) => setCompare([a, b])}
          onOpen={(id, stepKey) => {
            setCompare(null);
            if (id !== callExecutionId) return onOpenTrial?.(id, stepKey);
            if (seq?.steps.some((one) => one.key === stepKey))
              setSelectedKey(stepKey);
          }}
        />
      ) : null}
      {data.stopped_by_user &&
      data.collection !== "no_evidence" &&
      data.events.length > 0 ? (
        <Typography
          data-testid="stopped-by-user"
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {C.stoppedByUser}
        </Typography>
      ) : null}
      {data.collection === "infrastructure_lost" ? (
        <Typography
          data-testid="infrastructure-lost"
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {C.infrastructureLost}
        </Typography>
      ) : data.collection === "no_evidence" ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {data.stopped_by_user ? C.stoppedByUserNoEvidence : C.noEvidence}
        </Typography>
      ) : data.collection === "partial" || data.collection === "unavailable" ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {data.collection === "partial"
            ? C.partialCollection
            : C.unavailableCollection}
        </Typography>
      ) : null}
      {compare ? (
        <CompareSequence
          pair={compare}
          routes={comparison}
          isError={compared.isError}
          isFetching={compared.isFetching}
          onRetry={() => compared.refetch()}
          callerName={callerName}
          onStop={() => setCompare(null)}
          onPick={(stepKey) => {
            setCompare(null);
            setSelectedKey(stepKey);
          }}
        />
      ) : seq?.steps.length ? (
        <SequenceDiagram
          seq={seq}
          selected={selected}
          onSelect={setSelected}
          // Open in trace waits for the record's trace project. The transcript, Traces and step links hold the
          // latest attempt only, so an earlier attempt offers none of them.
          onOpenTrace={!attempt && data.project_id ? onOpenTrace : undefined}
          canOpenTrace={(traceId) => traceIds.includes(traceId)}
          onShowInTranscript={attempt ? undefined : showInTranscript}
          linkOf={attempt ? undefined : linkOf}
        />
      ) : null}
      {data.workers.some((one) => one.checks.length) ? (
        <WorkerChecks workers={data.workers} />
      ) : null}
      {data.placements.length ? (
        <PlacedChecks
          placements={data.placements}
          names={names}
          stepOf={(key) => seq?.steps.find((one) => one.key === key)?.n ?? null}
          onPick={setSelected}
        />
      ) : null}
      {notObserved ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {C.workersNotObserved(notObserved)}
        </Typography>
      ) : null}
      {unknown ? (
        <Typography
          data-testid="workers-unknown"
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {C.workersUnknown(unknown)}
        </Typography>
      ) : null}
      {noEnd ? (
        <Typography
          data-testid="workers-no-end"
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {C.workersNoEnd(noEnd)}
        </Typography>
      ) : null}
      {cutShort ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {C.workersCutShort(cutShort)}
        </Typography>
      ) : null}
      {bypassed ? (
        <Typography
          data-testid="workers-bypassed"
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {C.workersBypassed(bypassed)}
        </Typography>
      ) : null}
      {pastDeadline ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {C.workersPastDeadline(pastDeadline)}
        </Typography>
      ) : null}
      {cleanups.map((one) => (
        <Typography
          key={one.id}
          data-testid="worker-cleanup"
          sx={{ typography: "s3", color: "text.subtitle" }}
        >
          {one.text}
        </Typography>
      ))}
      {notDeclared ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {C.workersNotDeclared(notDeclared)}
        </Typography>
      ) : null}
      {data.events_omitted ? (
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {C.eventsOmitted(data.events_omitted)}
        </Typography>
      ) : null}
    </Stack>
  );
}

CallWorkersPanel.propTypes = {
  callExecutionId: PropTypes.string,
  // The call's status, so a call that ends while open is read again.
  callStatus: PropTypes.string,
  // The caller's name for the first lane.
  callerName: PropTypes.string,
  // When the call itself started, so a step's time lands on the recording's clock.
  callStartedAt: PropTypes.string,
  // Opens one of the call's traces in its Traces tab, at the step's span when it has one.
  onOpenTrace: PropTypes.func,
  // The traces the Traces tab lists: a step offers to open only one of these.
  traceIds: PropTypes.arrayOf(PropTypes.string),
  // Opens the transcript at a step: ({ turn, at }) with `at` in seconds from the record's start.
  onShowInTranscript: PropTypes.func,
  // An earlier attempt's id: its record, as the rerun kept it.
  attempt: PropTypes.string,
  // The run and the call's scenario, to line up the scenario's trials.
  testExecutionId: PropTypes.string,
  scenarioKey: PropTypes.string,
  // (callExecutionId, stepKey | null) → opens another trial of the scenario, on that step.
  onOpenTrial: PropTypes.func,
};
