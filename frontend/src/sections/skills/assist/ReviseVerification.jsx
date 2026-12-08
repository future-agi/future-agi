import { useEffect, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import { Alert, Box, Button, Stack, Typography } from '@mui/material';

import { isActiveSkillJob, useSkillTestRun, useSkillTestSuite } from 'src/api/skills/testing';
import ContentSkeleton from 'src/components/content-skeleton';
import ErrorState from 'src/components/error-state';
import Section from 'src/components/section';
import StatusBadge from 'src/components/status-badge';
import TestRunSetup from '../tests/TestRunSetup';
import TestRunResults from '../tests/TestRunResults';

const arm = (counts) => `answers passed ${counts.answerPassed} of ${counts.answerGraded} graded · selection passed ${counts.routingPassed} of ${counts.routingGraded} · delivery passed ${counts.deliveryPassed} of ${counts.deliveryGraded} · ${counts.completed} of ${counts.planned} attempts completed`;

// Raw server counts only. A diagnostic check never shows a percentage delta.
export function VerificationDelta({ verification, baseRevision, status }) {
  const shownStatus = status ?? verification.status;
  const active = isActiveSkillJob(shownStatus);
  const { decision } = verification;
  const diagnostic = verification.validity === 'diagnostic';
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
      {diagnostic ? (
        <Alert severity="info">Diagnostic check: the result is not independent improvement evidence. No answer delta is reported.{verification.validityReasons.length ? ` (${verification.validityReasons.join(' · ')})` : ''}</Alert>
      ) : verification.deltaPercentagePoints == null ? (
        <Alert severity="info">No answer delta is reported until every selected case has graded answers for both versions.</Alert>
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
  const { verification } = proposal;
  const runId = verification?.runId ?? startedRunId;
  const run = useSkillTestRun(skill.id, runId ?? undefined);
  const runStatus = run.data?.status;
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
      <Section title="Check this proposal" description="Results compare the proposal with its base draft on the cases selected for this run. Nothing was published.">
        <Stack spacing={1.5} sx={{ minWidth: 0 }}>
          {verification
            ? <VerificationDelta verification={verification} baseRevision={proposal.baseRevision} status={runStatus} />
            : <Typography variant="s1" role="status" aria-live="polite">Check started. Its counts appear here as it runs.</Typography>}
          <Box><Button size="small" variant="outlined" onClick={() => setShowResults((open) => !open)}>{showResults ? 'Hide check results' : 'Open check results'}</Button></Box>
          {showResults && <TestRunResults skillId={skill.id} runId={runId} canWrite={canWrite} />}
        </Stack>
      </Section>
    );
  }
  if (suite.isLoading) return <ContentSkeleton variant="rows" rows={2} label="Loading saved test cases" />;
  if (suite.isError) return <ErrorState title="Could not load saved test cases" onRetry={suite.refetch} />;
  const saved = suite.data?.cases ?? [];
  const caseIds = proposal.exposedCaseIds.filter((id) => saved.some((item) => item.id === id));
  const omitted = proposal.exposedCaseIds.filter((id) => !caseIds.includes(id));
  return (
    <Section title="Check this proposal" description="Compare the proposal with its base draft using the current saved cases. The preview identifies changes since the original failures. This is a separate, paid run that you confirm.">
      {omitted.length > 0 && (
        <Alert severity="warning">Original cases omitted because they are no longer saved: {omitted.join(', ')}.</Alert>
      )}
      {!digest ? (
        <Alert severity="info">The proposal files are no longer available to check.</Alert>
      ) : !caseIds.length ? (
        <Alert severity="info">The failing test cases are no longer in the saved suite. A check needs saved test cases.</Alert>
      ) : (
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
      )}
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
