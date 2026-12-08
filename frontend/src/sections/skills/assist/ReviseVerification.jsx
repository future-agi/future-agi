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

const arm = (counts) => `answers passed ${counts.answerPassed} of ${counts.answerGraded} graded · selection passed ${counts.routingPassed} of ${counts.routingGraded} · delivery passed ${counts.deliveryPassed} of ${counts.deliveryGraded} · ${counts.completed} of ${counts.planned} attempts completed`;

// The server's validity reasons in plain words. A reason added later still reads as words.
const VALIDITY_REASONS = {
  assistance_exposure: 'these test cases were used to write the proposal',
  diagnostic_requested: 'the check ran as a diagnostic',
  case_overlap: 'a file overlaps a test case',
  evaluation_material: 'a file was classified as evaluation material',
  known_answer_keys: 'answer keys were not ruled out',
};
const validityReason = (code) => VALIDITY_REASONS[code] ?? String(code).replaceAll('_', ' ');

// Shown only while some original failing cases are still saved, so `total` is at least 2.
const omittedSentence = (count, total) =>
  `${count} of the ${total} original failing test cases ${count === 1 ? 'is' : 'are'} no longer saved, so this check leaves ${count === 1 ? 'it' : 'them'} out.`;

// Raw server counts only. The delta is the server's value and shows only for a reviewed check
// whose every selected test case has graded answers in both versions (the server sends null otherwise).
export function VerificationDelta({ verification, baseRevision, status }) {
  const shownStatus = status ?? verification.status;
  const active = isActiveSkillJob(shownStatus);
  const { decision } = verification;
  const reasons = verification.validityReasons ?? [];
  return (
    <Stack spacing={1} sx={{ minWidth: 0 }}>
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
        <Typography variant="m3">Proposal compared with base draft r{baseRevision}</Typography>
        <StatusBadge status={shownStatus} />
      </Stack>
      <Typography variant="s1" sx={{ fontVariantNumeric: 'tabular-nums' }}>Proposal: {arm(verification.proposal)}</Typography>
      <Typography variant="s1" sx={{ fontVariantNumeric: 'tabular-nums' }}>Base draft r{baseRevision}: {arm(verification.base)}</Typography>
      {active ? (
        <Typography variant="s3" color="text.secondary" role="status" aria-live="polite">Check in progress. Counts update as attempts finish.</Typography>
      ) : (
        <Typography variant="s1" role="status" aria-live="polite">{decision.improvedCases} improved · {decision.regressedCases} regressed or mixed · {decision.unchangedCases} unchanged · {decision.unmatchedCases} unmatched</Typography>
      )}
      {verification.validity === 'diagnostic' ? (
        <Alert severity="info">
          Diagnostic check: the result is not independent evidence of improvement, so no answer delta is reported.
          {reasons.length > 0 && ` Why: ${reasons.map(validityReason).join('; ')}.`}
        </Alert>
      ) : verification.deltaPercentagePoints == null ? (
        <Alert severity="info">No answer delta is reported: not every selected test case has graded answers for both versions.</Alert>
      ) : (
        <Typography variant="s3" color="text.secondary">{`${verification.deltaPercentagePoints > 0 ? '+' : ''}${verification.deltaPercentagePoints} percentage points against the base draft (descriptive answer difference)`}</Typography>
      )}
    </Stack>
  );
}
VerificationDelta.propTypes = { verification: PropTypes.object.isRequired, baseRevision: PropTypes.number, status: PropTypes.string };

export default function ReviseVerification({ skill, proposal, onRefresh }) {
  const suite = useSkillTestSuite(skill.id);
  const [startedRunId, setStartedRunId] = useState(null);
  const [showResults, setShowResults] = useState(false);
  const resultsId = useId();
  const { verification } = proposal;
  const runId = verification?.runId ?? startedRunId;
  const run = useSkillTestRun(skill.id, runId ?? undefined);
  const runStatus = run.data?.status;
  const progress = `${run.data?.counts?.finished}:${run.data?.counts?.graded}`;
  const seenProgress = useRef(null);
  // The run's own counts do not split by version, so while the check runs, reload the proposal's
  // per-version counts each time more attempts finish or are graded. The proposal shown on first
  // sight is already current; refreshing never starts work.
  useEffect(() => {
    if (!runId || !isActiveSkillJob(runStatus)) return;
    const previous = seenProgress.current;
    seenProgress.current = { runId, progress };
    if (previous?.runId === runId && previous.progress !== progress) onRefresh?.();
  }, [runId, runStatus, progress, onRefresh]);
  const refreshed = useRef(null);
  // Reload the proposal's stored counts once the check settles; refreshing never starts work.
  useEffect(() => {
    if (!runStatus || isActiveSkillJob(runStatus) || verification?.status === runStatus) return;
    const key = `${runId}:${runStatus}`;
    if (refreshed.current === key) return;
    refreshed.current = key;
    onRefresh?.();
  }, [runId, runStatus, verification?.status, onRefresh]);
  const digest = proposal.comparison?.capabilities?.afterDigest;
  const canWrite = skill.permissions?.canRunTests === true;

  if (runId) {
    return (
      <Section title="Check this proposal" description="Results compare the proposal with its base draft on the test cases selected for this run. Nothing was published.">
        <Stack spacing={1.5} sx={{ minWidth: 0 }}>
          {verification
            ? <VerificationDelta verification={verification} baseRevision={proposal.baseRevision} status={runStatus} />
            : <Typography variant="s1" role="status" aria-live="polite">Check started. Its counts appear here as it runs.</Typography>}
          <Box>
            <Button size="small" variant="outlined" aria-expanded={showResults} aria-controls={showResults ? resultsId : undefined} onClick={() => setShowResults((open) => !open)}>
              {showResults ? 'Hide check results' : 'Open check results'}
            </Button>
          </Box>
          {showResults && <Box id={resultsId} sx={{ minWidth: 0 }}><TestRunResults skillId={skill.id} runId={runId} canWrite={canWrite} /></Box>}
        </Stack>
      </Section>
    );
  }

  // The check runs the original failing cases as they are saved now. Cases removed from the suite are
  // named here; the preview then lists every case that changed or is left out before anything is paid.
  const saved = suite.data?.cases ?? [];
  const caseIds = proposal.exposedCaseIds.filter((id) => saved.some((item) => item.id === id));
  const omitted = proposal.exposedCaseIds.filter((id) => !caseIds.includes(id));
  let content;
  if (!digest) {
    content = <Alert severity="info">The proposal files are no longer available to check.</Alert>;
  } else if (suite.isLoading) {
    content = <ContentSkeleton variant="rows" rows={2} label="Loading saved test cases" />;
  } else if (suite.isError) {
    content = <ErrorState title="Could not load saved test cases" onRetry={suite.refetch} />;
  } else if (!caseIds.length) {
    content = <Alert severity="info">The failing test cases are no longer in the saved suite. A check needs saved test cases.</Alert>;
  } else {
    content = (
      <Stack spacing={1.5} sx={{ minWidth: 0 }}>
        {omitted.length > 0 && (
          <Alert severity="warning">
            <Stack spacing={0.5}>
              <span>{omittedSentence(omitted.length, proposal.exposedCaseIds.length)}</span>
              <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
                {omitted.map((id) => <IdentityChip key={id} value={id} label="Test case ID" kind="id" inline />)}
              </Stack>
            </Stack>
          </Alert>
        )}
        <TestRunSetup
          skill={skill}
          suite={suite.data}
          caseIds={caseIds}
          candidate={{ kind: 'assist_proposal', proposalId: proposal.id, digest }}
          verification={{ baseRevision: proposal.baseRevision }}
          compact
          onStarted={(started) => {
            setStartedRunId(started.id);
            onRefresh?.();
          }}
        />
      </Stack>
    );
  }
  return (
    <Section title="Check this proposal" description="A separate, paid run that you confirm: the proposal and its base draft on the failing test cases as they are saved now. The preview lists any that changed since they failed. Nothing is published.">
      {content}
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
