import { useEffect, useId, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import { Alert, Box, Button, Stack, Typography } from '@mui/material';

import { isActiveSkillJob, useSkillTestRun, useSkillTestSuite } from 'src/api/skills/testing';
import ContentSkeleton from 'src/components/content-skeleton';
import ErrorState from 'src/components/error-state';
import Section from 'src/components/section';
import StatusBadge from 'src/components/status-badge';
import IdentityChip from '../components/IdentityChip';
import TestRunSetup from '../tests/TestRunSetup';
import TestRunResults from '../tests/TestRunResults';

// One version's side of the check, in the server's raw counts.
const sideSummary = (side) => [
  `answers passed ${side.answerPassed} of ${side.answerGraded} graded`,
  `selection passed ${side.routingPassed} of ${side.routingGraded}`,
  `delivery passed ${side.deliveryPassed} of ${side.deliveryGraded}`,
  `${side.completed} of ${side.planned} attempts completed`,
].join(' · ');

// Plain words for the server's validity reason codes. A code this list does not know yet still reads as words.
const REASON_WORDS = {
  assistance_exposure: 'these test cases were used to write the proposal',
  diagnostic_requested: 'the check ran as a diagnostic',
  case_overlap: 'a file overlaps a test case',
  evaluation_material: 'a file was classified as evaluation material',
  known_answer_keys: 'answer keys were not ruled out',
};
const reasonWords = (code) => REASON_WORDS[code] ?? String(code).split('_').join(' ');

// Only shown while at least one original failing case is still saved, so `total` is always 2 or more.
const omissionText = (count, total) => {
  const single = count === 1;
  return `${count} of the ${total} original failing test cases ${single ? 'is' : 'are'} no longer saved, so this check leaves ${single ? 'it' : 'them'} out.`;
};

// The server sends a delta only for a reviewed check in which every selected test case has graded answers
// in both versions; otherwise the delta is null and this says why none is shown. Nothing is computed here.
function DeltaNotice({ verification }) {
  if (verification.validity === 'diagnostic') {
    const reasons = verification.validityReasons ?? [];
    const why = reasons.length ? ` Why: ${reasons.map(reasonWords).join('; ')}.` : '';
    return <Alert severity="info">{`Diagnostic check: the result is not independent evidence of improvement, so no answer delta is reported.${why}`}</Alert>;
  }
  const delta = verification.deltaPercentagePoints;
  if (delta == null) {
    return <Alert severity="info">No answer delta is reported: not every selected test case has graded answers for both versions.</Alert>;
  }
  return (
    <Typography variant="s3" color="text.secondary">
      {`${delta > 0 ? '+' : ''}${delta} percentage points against the base draft (descriptive answer difference)`}
    </Typography>
  );
}
DeltaNotice.propTypes = { verification: PropTypes.object.isRequired };

export function VerificationDelta({ verification, baseRevision, status }) {
  const currentStatus = status ?? verification.status;
  const { decision } = verification;
  return (
    <Stack spacing={1} sx={{ minWidth: 0 }}>
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
        <Typography variant="m3">Proposal compared with base draft r{baseRevision}</Typography>
        <StatusBadge status={currentStatus} />
      </Stack>
      <Typography variant="s1" sx={{ fontVariantNumeric: 'tabular-nums' }}>Proposal: {sideSummary(verification.proposal)}</Typography>
      <Typography variant="s1" sx={{ fontVariantNumeric: 'tabular-nums' }}>Base draft r{baseRevision}: {sideSummary(verification.base)}</Typography>
      {isActiveSkillJob(currentStatus) ? (
        <Typography variant="s3" color="text.secondary" role="status" aria-live="polite">Check in progress. Counts update as attempts finish.</Typography>
      ) : (
        <Typography variant="s1" role="status" aria-live="polite">
          {`${decision.improvedCases} improved · ${decision.regressedCases} regressed or mixed · ${decision.unchangedCases} unchanged · ${decision.unmatchedCases} unmatched`}
        </Typography>
      )}
      <DeltaNotice verification={verification} />
    </Stack>
  );
}
VerificationDelta.propTypes = { verification: PropTypes.object.isRequired, baseRevision: PropTypes.number, status: PropTypes.string };

export default function ReviseVerification({ skill, proposal, onRefresh }) {
  const suite = useSkillTestSuite(skill.id);
  const [startedRunId, setStartedRunId] = useState(null);
  const [resultsOpen, setResultsOpen] = useState(false);
  const resultsId = useId();
  const { verification } = proposal;
  const runId = verification?.runId ?? startedRunId;
  const run = useSkillTestRun(skill.id, runId ?? undefined);
  const runStatus = run.data?.status;
  const running = Boolean(runId) && isActiveSkillJob(runStatus);
  const progress = running ? `${run.data?.counts?.finished}:${run.data?.counts?.graded}` : null;

  // The run's own counts are not split by version. While the check runs, reload the proposal for its
  // per-version counts whenever more attempts finish or are graded. The first sight of a run reloads
  // nothing, since the proposal was just read. A reload never starts work.
  const lastSeen = useRef({ runId: null, progress: null });
  useEffect(() => {
    if (!running) return;
    const before = lastSeen.current;
    lastSeen.current = { runId, progress };
    if (before.runId === runId && before.progress !== progress) onRefresh?.();
  }, [running, runId, progress, onRefresh]);

  // Once the check settles, reload the proposal once so its stored counts catch up with the run.
  const settledKey = useRef(null);
  useEffect(() => {
    if (!runId || !runStatus || isActiveSkillJob(runStatus) || verification?.status === runStatus) return;
    const key = `${runId}:${runStatus}`;
    if (settledKey.current === key) return;
    settledKey.current = key;
    onRefresh?.();
  }, [runId, runStatus, verification?.status, onRefresh]);

  const canWrite = skill.permissions?.canRunTests === true;
  const proposalDigest = proposal.comparison?.capabilities?.afterDigest;

  if (runId) {
    return (
      <Section title="Check this proposal" description="Results compare the proposal with its base draft on the test cases selected for this run. Nothing was published.">
        <Stack spacing={1.5} sx={{ minWidth: 0 }}>
          {verification ? (
            <VerificationDelta verification={verification} baseRevision={proposal.baseRevision} status={runStatus} />
          ) : (
            <Typography variant="s1" role="status" aria-live="polite">Check started. Its counts appear here as it runs.</Typography>
          )}
          <Box>
            <Button size="small" variant="outlined" aria-expanded={resultsOpen} aria-controls={resultsOpen ? resultsId : undefined} onClick={() => setResultsOpen((open) => !open)}>
              {resultsOpen ? 'Hide check results' : 'Open check results'}
            </Button>
          </Box>
          {resultsOpen && (
            <Box id={resultsId} sx={{ minWidth: 0 }}>
              <TestRunResults skillId={skill.id} runId={runId} canWrite={canWrite} />
            </Box>
          )}
        </Stack>
      </Section>
    );
  }

  // The check runs the original failing test cases as they are saved now. Any that left the suite are
  // named here; the run preview then lists every case that changed or is left out before anything is paid.
  const savedIds = new Set((suite.data?.cases ?? []).map((item) => item.id));
  const keptIds = proposal.exposedCaseIds.filter((id) => savedIds.has(id));
  const droppedIds = proposal.exposedCaseIds.filter((id) => !savedIds.has(id));
  const handleStarted = (started) => {
    setStartedRunId(started.id);
    onRefresh?.();
  };

  let body;
  if (!proposalDigest) {
    body = <Alert severity="info">The proposal files are no longer available to check.</Alert>;
  } else if (suite.isLoading) {
    body = <ContentSkeleton variant="rows" rows={2} label="Loading saved test cases" />;
  } else if (suite.isError) {
    body = <ErrorState title="Could not load saved test cases" onRetry={suite.refetch} />;
  } else if (keptIds.length === 0) {
    body = <Alert severity="info">The failing test cases are no longer in the saved suite. A check needs saved test cases.</Alert>;
  } else {
    body = (
      <Stack spacing={1.5} sx={{ minWidth: 0 }}>
        {droppedIds.length > 0 && (
          <Alert severity="warning">
            <Stack spacing={0.5}>
              <span>{omissionText(droppedIds.length, proposal.exposedCaseIds.length)}</span>
              <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
                {droppedIds.map((id) => <IdentityChip key={id} value={id} label="Test case ID" kind="id" inline />)}
              </Stack>
            </Stack>
          </Alert>
        )}
        <TestRunSetup
          skill={skill}
          suite={suite.data}
          caseIds={keptIds}
          candidate={{ kind: 'assist_proposal', proposalId: proposal.id, digest: proposalDigest }}
          verification={{ baseRevision: proposal.baseRevision }}
          compact
          onStarted={handleStarted}
        />
      </Stack>
    );
  }

  return (
    <Section title="Check this proposal" description="A separate, paid run that you confirm: the proposal and its base draft on the failing test cases as they are saved now. The preview lists any that changed since they failed. Nothing is published.">
      {body}
    </Section>
  );
}
ReviseVerification.propTypes = {
  skill: PropTypes.shape({ id: PropTypes.string.isRequired, permissions: PropTypes.object }).isRequired,
  proposal: PropTypes.shape({
    id: PropTypes.string.isRequired,
    baseRevision: PropTypes.number,
    exposedCaseIds: PropTypes.array.isRequired,
    comparison: PropTypes.object,
    verification: PropTypes.object,
  }).isRequired,
  onRefresh: PropTypes.func,
};
