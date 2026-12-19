import PropTypes from 'prop-types';
import { Alert, Box, Button, Stack, Typography } from '@mui/material';

import Section from 'src/components/section';
import StatusBadge from 'src/components/status-badge';
import EmptyState from 'src/components/empty-state';
import TextDiff from 'src/sections/skills/components/TextDiff';
import ChecksList from 'src/sections/skills/components/ChecksList';
import Money from 'src/sections/skills/components/Money';
import CapabilityChanges from 'src/sections/skills/review/CapabilityChanges';
import ReviseVerification from './ReviseVerification';

const contentAt = (files, path) => files.find((file) => file.path === path)?.content ?? '';

// A revision shows the server's diff of exactly what saving would write. Other kinds compare
// the saved draft that was reviewed with the proposed files here.
function FileDiffs({ proposal, beforeFiles }) {
  const serverDiff = proposal.kind === 'revise' ? proposal.comparison?.diff : null;
  if (serverDiff) {
    return serverDiff.files
      .filter((file) => file.status !== 'unchanged')
      .map((file) => (
        <Section key={file.path} title={`${file.path} · ${file.status}`}>
          <TextDiff fromText={file.fromText ?? ''} toText={file.toText ?? ''} fromTitle="Saved draft" toTitle="Proposed draft" fromMissing={file.status === 'added'} toMissing={file.status === 'removed'} />
        </Section>
      ));
  }
  const proposedFiles = proposal.proposal.files ?? [];
  const paths = [...new Set([...beforeFiles, ...proposedFiles].map((file) => file.path))].sort();
  return paths
    .filter((path) => contentAt(beforeFiles, path) !== contentAt(proposedFiles, path))
    .map((path) => <Section key={path} title={path}><TextDiff fromText={contentAt(beforeFiles, path)} toText={contentAt(proposedFiles, path)} fromTitle="Saved draft" toTitle="Proposed draft" /></Section>);
}
FileDiffs.propTypes = {
  proposal: PropTypes.shape({ kind: PropTypes.string.isRequired, proposal: PropTypes.object.isRequired, comparison: PropTypes.object }).isRequired,
  beforeFiles: PropTypes.arrayOf(PropTypes.shape({ path: PropTypes.string.isRequired, content: PropTypes.string.isRequired })).isRequired,
};

export default function AssistProposal({ skill, proposal, beforeFiles, isStale, applying, onApply, onUseSummary, onRefresh }) {
  if (proposal.payloadExpired) return <EmptyState variant="no-results" title="Proposal details expired" description="The proposal text is no longer retained. Start a new preview to request another suggestion." />;
  if (proposal.status !== 'completed' || !proposal.proposal) return null;
  const proposed = proposal.proposal;
  const isRevision = proposal.kind === 'revise';
  const exposedCount = proposal.exposedCaseIds.length;
  const applyText = isRevision ? { idle: 'Save as draft', busy: 'Saving…' } : { idle: 'Apply to draft', busy: 'Applying…' };
  return (
    <Stack spacing={2} sx={{ minWidth: 0 }}>
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
        <Typography variant="m3">Review the suggestion</Typography>
        <StatusBadge status="suggested" label="AI suggestion" />
        <Typography variant="s3" color="text.secondary">Private · saved draft r{proposal.baseRevision}</Typography>
      </Stack>
      {isStale && <Alert severity="warning">The draft changed after this suggestion. Review a new preview; this proposal will not replace your later edits.</Alert>}
      {proposal.kind === 'description' && <Alert severity="info">Suggested from these examples, not verified improvement. Test fresh requests before promoting. The {exposedCount} selected {exposedCount === 1 ? 'example is' : 'examples are'} now marked as exposed to assistance.</Alert>}
      {isRevision && (
        <Alert severity="info">
          Suggested from failing examples, not verified. The {exposedCount} selected test {exposedCount === 1 ? 'case is' : 'cases are'} now marked as used in assistance, so checks on {exposedCount === 1 ? 'it' : 'them'} are diagnostic only.
        </Alert>
      )}
      {proposal.missingInformation.length > 0 && (
        <Section title="Missing facts to resolve" description="Questions and TODOs are not verified policy.">
          <Box component="ul" sx={{ m: 0, pl: 2 }}>
            {proposal.missingInformation.map((question, index) => <Typography component="li" variant="s1" key={index}>{question}</Typography>)}
          </Box>
        </Section>
      )}
      {proposal.kind === 'summary' ? (
        <Section title="Suggested version note" description="AI suggestion — review before publishing.">
          <Typography variant="s1" sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{proposed.summary}</Typography>
        </Section>
      ) : <FileDiffs proposal={proposal} beforeFiles={beforeFiles} />}
      {isRevision && (
        <Section title="Permission changes" description="Recognized declarations in the changed files.">
          <CapabilityChanges changes={proposal.comparison?.capabilities ?? null} summary />
        </Section>
      )}
      {proposed.reason && <Typography variant="s1">{proposed.reason}</Typography>}
      {proposed.tradeoffs?.length > 0 && <Section title="Tradeoffs"><Box component="ul" sx={{ m: 0, pl: 2 }}>{proposed.tradeoffs.map((tradeoff, index) => <Typography component="li" variant="s1" key={index}>{tradeoff}</Typography>)}</Box></Section>}
      {proposal.checks && <Section title="Static checks"><ChecksList checks={proposal.checks} dense /></Section>}
      {proposal.metrics && <Typography variant="s3" color="text.secondary" sx={{ fontVariantNumeric: 'tabular-nums' }}>Provider estimate: <Money value={proposal.metrics.taskCost.knownEstimateUsd} />{!proposal.metrics.taskCost.complete ? ' · partial; some usage is unknown' : ''}. This is not a provider invoice.</Typography>}
      {isRevision && skill && <ReviseVerification skill={skill} proposal={proposal} onRefresh={onRefresh} />}
      <Typography variant="s3" color="text.secondary">
        {isRevision ? 'Nothing is published or promoted. Saving only replaces your draft with these files.' : 'Nothing is published or promoted. Applying a proposal only changes your draft.'}
      </Typography>
      <Box>
        {proposal.kind === 'summary' ? (
          <Button variant="outlined" disabled={isStale || !onUseSummary} onClick={() => onUseSummary(proposed.summary)}>Use in editable note</Button>
        ) : (
          <Button variant="outlined" disabled={isStale || applying} onClick={onApply}>{applying ? applyText.busy : applyText.idle}</Button>
        )}
      </Box>
    </Stack>
  );
}

AssistProposal.propTypes = {
  skill: PropTypes.object,
  proposal: PropTypes.shape({
    id: PropTypes.string, status: PropTypes.string.isRequired, kind: PropTypes.string.isRequired, proposal: PropTypes.object, payloadExpired: PropTypes.bool, baseRevision: PropTypes.number,
    missingInformation: PropTypes.array.isRequired, exposedCaseIds: PropTypes.array.isRequired, checks: PropTypes.object, metrics: PropTypes.object, comparison: PropTypes.object, verification: PropTypes.object,
  }).isRequired,
  beforeFiles: PropTypes.arrayOf(PropTypes.shape({ path: PropTypes.string.isRequired, content: PropTypes.string.isRequired })).isRequired,
  isStale: PropTypes.bool.isRequired,
  applying: PropTypes.bool,
  onApply: PropTypes.func.isRequired,
  onUseSummary: PropTypes.func,
  onRefresh: PropTypes.func,
};
