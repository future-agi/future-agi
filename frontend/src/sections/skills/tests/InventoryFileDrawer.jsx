import PropTypes from 'prop-types';
import { Box, Button, Drawer, IconButton, Stack, Typography } from '@mui/material';
import { readContextText } from 'src/api/skills/context-production';
import { skillV11Result, useSkillV11Query } from 'src/api/skills/testing';
import { readSkillFile } from 'src/api/skills';
import { endpoints } from 'src/api/skills/endpoints';
import { mapAssist } from 'src/api/skills/v11-mappers';
import axios from 'src/utils/axios';
import ContentSkeleton from 'src/components/content-skeleton';
import ErrorState from 'src/components/error-state';
import Iconify from 'src/components/iconify';
import IdentityChip from '../components/IdentityChip';

import { verifyInventoryText } from './verifyInventoryText';
import './testIcons';

// One file of one arm of an AI proposal check, read from the proposal record itself; undefined when
// it can't be shown. The arm is chosen by the bundle's digest, never by the author's current draft,
// and the caller still checks the text against the reviewed sha256.
const proposalArmText = (proposal, proposalId, bundleDigest, path) => {
  const { comparison } = proposal;
  const readable = Boolean(bundleDigest && comparison) && proposal.id === proposalId && proposal.kind === 'revise' && proposal.status === 'completed' && proposal.payloadExpired === false;
  if (!readable) return undefined;
  const proposedText = proposal.proposal?.files?.find((item) => item.path === path)?.content;
  if (bundleDigest === comparison.capabilities.afterDigest) return proposedText;
  const baseArm = bundleDigest === comparison.capabilities.beforeDigest && bundleDigest === proposal.baseDigest;
  if (!baseArm) return undefined;
  // In the base arm a changed file's original text comes from the diff; an unchanged file's text is the proposed text.
  const entry = comparison.diff.files.find((item) => item.path === path);
  if (entry?.status === 'unchanged') return proposedText;
  return entry?.fromSha256 ? entry.fromText : undefined;
};

export default function InventoryFileDrawer({ subjectId, subjectKind, proposalId, candidate, bundle, file, onClose }) {
  // A proposal arm is read only from that proposal, and only as this skill's own snapshot.
  const proposalArm = Boolean(proposalId) && subjectKind === 'skill' && subjectId === bundle.skillId && candidate?.digest === bundle.digest;
  const supported = Boolean(candidate && bundle.skillId && (proposalId ? proposalArm : candidate.version || candidate.draftRevision || candidate.draft_revision));
  const query = useSkillV11Query({
    parts: ['test-inventory-file', subjectKind, subjectId, candidate, bundle.digest, file.path, file.sha256, proposalId ?? null],
    enabled: Boolean(supported),
    load: async (config) => {
      if (proposalArm) {
        const proposal = mapAssist(skillV11Result(await axios.get(endpoints.assistProposal(subjectId, proposalId), config)));
        const armText = proposalArmText(proposal, proposalId, bundle.digest, file.path);
        if (typeof armText !== 'string') throw new Error('The complete file is unavailable.');
        return verifyInventoryText(armText, file.sha256);
      }
      const revision = candidate.draftRevision ?? candidate.draft_revision;
      let text;
      if (subjectKind === 'agent_context') {
        if (bundle.skillId !== subjectId) throw new Error('The inventory source is unavailable.');
        const result = await readContextText({ contextId: subjectId, number: candidate.version, revision, path: file.path, expectedDigest: bundle.digest, expectedSha256: file.sha256, config });
        text = result.text;
      } else if (revision != null) {
        const draft = skillV11Result(await axios.get(endpoints.draft(bundle.skillId), config));
        if (draft.revision !== revision) throw new Error('The saved draft changed. Preview again.');
        text = draft.files.find((item) => item.path === file.path)?.content;
      } else {
        const result = await readSkillFile(bundle.skillId, candidate.version, file.path, config.signal, config.headers);
        text = result.text;
      }
      if (typeof text !== 'string') throw new Error('The complete file is unavailable.');
      return verifyInventoryText(text, file.sha256);
    },
  });
  return <Drawer open anchor="right" onClose={onClose} aria-labelledby="inventory-file-title" PaperProps={{ sx: { width: { xs: '100%', sm: 560 }, maxWidth: '100vw', p: 3 } }}>
    <Stack spacing={1.5}>
      <Stack direction="row" justifyContent="space-between" alignItems="center"><Typography id="inventory-file-title" component="h2" variant="m1" sx={{ overflowWrap: 'anywhere' }}>{file.path}</Typography><IconButton aria-label="Close" onClick={onClose}><Iconify icon="solar:close-linear" /></IconButton></Stack>
      {typeof query.data !== 'string' && <IdentityChip value={file.sha256} label="Digest" />}
      {!supported ? <Typography variant="s1">This file&apos;s content isn&apos;t available for inspection.</Typography> : query.isLoading ? <ContentSkeleton variant="panel" label="Loading the attested file" /> : query.isError ? <ErrorState title="This file's content isn't available for inspection." detail="The complete file must match the inventory digest before it can be shown." onRetry={query.refetch} /> : typeof query.data === 'string' && <><Stack direction="row" spacing={1} flexWrap="wrap" alignItems="center"><Typography variant="s3" color="text.secondary">Matches the reviewed file.</Typography><IdentityChip value={file.sha256} label="Digest" /></Stack><Box component="pre" tabIndex={0} sx={{ m: 0, typography: 's1', fontFamily: 'monospace', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{query.data}</Box></>}
      <Box sx={{ pt: 1.5, borderTop: 1, borderColor: 'divider' }}><Button variant="outlined" onClick={onClose}>Close file</Button></Box>
    </Stack>
  </Drawer>;
}
InventoryFileDrawer.propTypes = {
  subjectId: PropTypes.string,
  subjectKind: PropTypes.string,
  // Set when the inventory is an AI proposal check's: both of its arms are read from this proposal.
  proposalId: PropTypes.string,
  candidate: PropTypes.object,
  bundle: PropTypes.object.isRequired,
  file: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
