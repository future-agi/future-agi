import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Alert, Box, Button, IconButton, Menu, MenuItem, Stack, Tab, TextField, Tooltip, Typography } from "@mui/material";

import {
  getSkillErrorCode,
  useDiscardSkillDraft,
  useSkillsLimits,
} from "src/api/skills";
import { useSkillTestingOptions } from "src/api/skills/testing";
import { paths } from "src/routes/paths";
import Iconify from "src/components/iconify";
import ActionReason from "../components/ActionReason";
import ObjectHeader from "../components/ObjectHeader";
import useDraftChecks from "./useDraftChecks";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import { ConfirmDialog } from "src/components/custom-dialog";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import FileTree from "src/sections/skills/components/FileTree";
import { effectiveLimits } from "src/sections/skills/constants";
import ChecksList from "src/sections/skills/components/ChecksList";
import SkillMarkdownPreview from "src/sections/skills/components/SkillMarkdownPreview";
import EditorTestsPanel from '../tests/EditorTestsPanel';
import AssistPanel from '../assist/AssistPanel';
import ContextLinksPanel from '../contexts/ContextLinksPanel';
import HotfixHeadReview from './HotfixHeadReview';
import RecoverableDraftChanges from './RecoverableDraftChanges';
import CheckpointCapPanel, { isCheckpointCapError } from './CheckpointCapPanel';
import J1MigrationDraftRecovery from './J1MigrationDraftRecovery';
import DraftChecksPanel from "./DraftChecksPanel";
import DraftConflictDialog from "./DraftConflictDialog";
import PublishDialog from "./PublishDialog";
import SkillFileEditor from "./SkillFileEditor";
import SkillDocumentEditor from "./SkillDocumentEditor";
import useDraftSession from "./useDraftSession";
import useUnsavedNavigation from "./useUnsavedNavigation";

// Context draft layout (UXF-01). The AGENTS.md editor must keep room for 20 lines at desktop widths and
// 12 on a phone however much sits around it: its height is fixed from these floors, and the page scrolls
// instead of squeezing it. The viewport terms only let it grow on tall screens.
export const CONTEXT_EDITOR_LINES = { desktop: 20, phone: 12 };
const EDITOR_LINE_PX = 21; // the tallest line Monaco uses at its default font size (macOS)
const EDITOR_FRAME_PX = 52; // file-name bar and border around the text
const editorMinHeight = (lines) => lines * EDITOR_LINE_PX + EDITOR_FRAME_PX;
const COLUMN_EXTRA_PX = 52; // Edit/Preview switch and the gap under it
const FLOOR_MARGIN_PX = 16;
const PHONE_HEADROOM_LINES = 4;
const SECOND_ROW_PX = 224; // md only: Checks/Tests row (at most 200px) and its gap share the grid height
const columnFloor = (lines) => editorMinHeight(lines) + COLUMN_EXTRA_PX + FLOOR_MARGIN_PX;
export const contextEditorLayout = {
  desktopFloor: columnFloor(CONTEXT_EDITOR_LINES.desktop),
  mdFloor: columnFloor(CONTEXT_EDITOR_LINES.desktop) + SECOND_ROW_PX,
  phoneRow: columnFloor(CONTEXT_EDITOR_LINES.phone + PHONE_HEADROOM_LINES),
  editorFloor: editorMinHeight(CONTEXT_EDITOR_LINES.phone),
};
const contextGridSx = {
  flexGrow: { xs: 1, md: 0 },
  flexShrink: 0,
  flexBasis: 'auto',
  height: {
    md: `clamp(${contextEditorLayout.mdFloor}px, calc(100vh - 100px), 1600px)`,
    lg: `clamp(${contextEditorLayout.desktopFloor}px, calc(100vh - 300px), 1400px)`,
  },
  gridTemplateRows: { xs: `minmax(${contextEditorLayout.phoneRow}px, 1fr)`, md: 'minmax(0, 1fr) auto', lg: 'minmax(0, 1fr)' },
};
const savingState = (session) => session.dirty || session.status === 'saving';
// Opening or closing AI assistance only rewrites these params on the editor's own route; the session stays mounted, so no edits are at risk.
const ASSIST_PARAMS = ['assist', 'run', 'case', 'cases'];
// Assistance kinds the editor opens from its `assist` param; summaries open only inside the publish review.
const EDITOR_ASSIST_KINDS = ['draft', 'description', 'revise'];
const contextReadOnly = (path) => /^(skills|\.futureagi)(\/|$)/i.test(path);
const contextReserved = (path) => contextReadOnly(path) || /(^|\/)(AGENTS|CLAUDE|GEMINI|SKILL)\.md$/i.test(path);
const DELETION_OPERATION = 'checkpoint-delete:';

function EditorSession({ skill, initialDraft, refetchDraft, kind = 'skill', resourceApi, scopeKey = '', contextControls = {}, readOnlyFiles = [], readOnlyFileQuery, onSelectReadOnlyFile, onDraftRevisionChange, onReview }) {
  const isContext = kind === 'agent_context';
  const root = isContext ? 'AGENTS.md' : 'SKILL.md';
  const navigate = useNavigate();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const [mobilePanel, setMobilePanel] = useState(params.get('tab') === 'tests' ? 'review' : 'editor');
  const [panel, setPanel] = useState(params.get('tab') === 'tests' ? 'tests' : 'checks');
  const assistParam = !isContext && EDITOR_ASSIST_KINDS.includes(params.get('assist')) ? params.get('assist') : null;
  const sourceRunId = params.get('run');
  // A revision from failures arrives with the failing test cases picked on the run; the panel shows them checked for the author to confirm.
  const failingCaseIds = (params.get('cases') || '').split(',').filter(Boolean);
  const openAssist = (value, selection = {}) => setParams((previous) => {
    const next = new URLSearchParams(previous);
    next.set('assist', value);
    if (selection.sourceRunId) next.set('run', selection.sourceRunId);
    if (selection.caseId) next.set('case', selection.caseId);
    // Only a revision carries a case list; any other kind drops one left over from an earlier revision.
    if (selection.caseIds?.length) next.set('cases', selection.caseIds.join(','));
    else next.delete('cases');
    return next;
  });
  const closeAssist = () => setParams((previous) => { const next = new URLSearchParams(previous); next.delete('assist'); return next; });
  const [actionAnchor, setActionAnchor] = useState(null);
  const [hasEdited, setHasEdited] = useState(false);
  const [discardOpen, setDiscardOpen] = useState(false);
  const [conflictOpen, setConflictOpen] = useState(false);
  const [discardConflict, setDiscardConflict] = useState(false);
  const [publishDraft, setPublishDraft] = useState(null);
  const [preparing, setPreparing] = useState(false);
  const [operationError, setOperationError] = useState(null);
  const [serverDraft, setServerDraft] = useState(null);
  const legacyDiscard = useDiscardSkillDraft(skill.id);
  // Skill and context drafts are both checked against the server's SKILLS_MAX_FILES.
  const limits = effectiveLimits(useSkillsLimits().data);
  const options = useSkillTestingOptions();
  // When AI drafting is off for the workspace nothing about it is shown; a missing permission keeps the disabled button and its tooltip.
  const assistOn = Boolean(options.data?.assistEnabled);
  const assistKind = assistOn ? assistParam : null;
  // The recovery view has no editor/autosave competing with suspension. Its
  // explicit flush binds the checkpoint to the current saved recovery digest.
  const migrationRecovery = !isContext && params.get('preserve') === 'migration';
  const session = useDraftSession(skill.id, initialDraft, migrationRecovery || preparing || discardOpen || Boolean(publishDraft), resourceApi);
  useEffect(() => { if (session.dirty || ['saving', 'error', 'conflict'].includes(session.status) || session.revision !== initialDraft.revision) setHasEdited(true); }, [session.dirty, session.status, session.revision, initialDraft.revision]);
  // Linked skills and settings stay in one summary row until opened. Work that is waiting for the author
  // opens it: skills proposed by a migration, or a dependency/head update that needs its retry.
  const proposedLinksPending = isContext && Array.isArray(contextControls.proposedLinks) && contextControls.proposedLinks.length > 0 && !(initialDraft.contextSpec?.links?.length);
  const [detailsOpen, setDetailsOpen] = useState(Boolean(proposedLinksPending));
  // A draft behind the latest version offers its head comparison in the notice, so it is reachable
  // without opening the panel; starting it opens the panel where the comparison and its tick live.
  const [compareRequest, setCompareRequest] = useState(0);
  useEffect(() => { if (isContext && session.mutationError) setDetailsOpen(true); }, [isContext, session.mutationError]);
  const validation = useDraftChecks(session.files, skill.name, 600, !isContext);
  const publishPending = !isContext && (savingState(session) || !validation.current);
  const latestSession = useRef(session);
  const deletionCheckpoint = useRef(null);
  // Edit sequence when the retained deletion checkpoint was first attempted.
  const deletionSequence = useRef(null);
  latestSession.current = session;
  const guard = useUnsavedNavigation(session.dirty || session.status === 'saving', { ownedParams: ASSIST_PARAMS });
  const [selectedPath, setSelectedPath] = useState(root);
  const [mode, setMode] = useState('edit');
  const [target, setTarget] = useState(null);
  const locked = preparing || discardOpen || Boolean(publishDraft) || legacyDiscard.isPending;
  const saving = session.status === 'saving';
  const ownedFile = session.files.find((item) => item.path === selectedPath);
  const linked = isContext && !ownedFile && readOnlyFiles.find((item) => item.path === selectedPath);
  // A missing linked read must not display the owned root under another path.
  const isLinked = Boolean(linked);
  const linkedData = readOnlyFileQuery?.scopeKey === scopeKey ? readOnlyFileQuery.data : null;
  const linkedContent = linked && linkedData?.path === selectedPath && linkedData?.revision === session.revision ? linkedData.text : null;
  const file = ownedFile || (linked && typeof linkedContent === 'string' ? { path: selectedPath, content: linkedContent } : null);
  const fileReadOnly = locked || Boolean(linked) || (isContext && contextReadOnly(selectedPath));
  const isMarkdown = /\.(md|markdown)$/i.test(file?.path ?? '');
  const stale = skill.latestVersion > (session.baseVersion ?? 0);
  const detailPath = isContext ? paths.dashboard.skills.contextDetail(skill.id) : paths.dashboard.skills.detail(skill.id);
  const files = [...session.files, ...readOnlyFiles.filter((item) => !session.files.some((owned) => owned.path === item.path)).map((item) => ({ ...item, readOnly: true }))];

  const missingRoot = isContext && !session.files.some((item) => item.path === root);
  const reservedPath = (path) => isContext && contextReserved(path) && !(missingRoot && path === root);
  const canAddRoot = files.length < limits.MAX_FILES && !files.some(({ path }) => {
    const lower = path.toLowerCase();
    return lower === 'agents.md' || lower.startsWith('agents.md/');
  });
  const createFile = (path) => {
    if (locked || reservedPath(path) || files.some((item) => item.path.toLowerCase() === path.toLowerCase())) return;
    session.edit([...session.files, { path, content: '' }]);
    setSelectedPath(path); setTarget(null); setMode('edit');
  };
  const showChecks = () => { setPanel('checks'); setMobilePanel('review'); };
  // Only a saved context revision with a digest compiled: one without has no tree to list, compare or publish.
  const incomplete = isContext && session.digest == null;
  const previewHead = locked || incomplete || !contextControls.previewHead ? undefined : (saved) => {
    if (saved.digest == null) throw Object.assign(new Error('Fix the errors in Checks before comparing with the latest version.'), { statusCode: 400 });
    return contextControls.previewHead(saved);
  };
  useEffect(() => {
    onDraftRevisionChange?.({ revision: session.revision, digest: session.digest });
  }, [session.revision, session.digest, onDraftRevisionChange]);
  useEffect(() => { if (session.status === 'conflict') setConflictOpen(true); }, [session.status]);
  useEffect(() => {
    if (isLinked) onSelectReadOnlyFile?.(selectedPath, session.revision);
  }, [isLinked, selectedPath, session.revision, onSelectReadOnlyFile]);

  const openFile = (path, line) => {
    if (!files.some((item) => item.path === path)) return;
    setSelectedPath(path); setTarget(line ? { line } : null);
    if (line) setMode('edit');
  };
  const startPublish = async () => {
    setPreparing(true); setOperationError(null);
    try {
      const saved = await session.flush();
      if (!saved) return;
      // The flushed draft is durable but this render may still carry dirty=true; navigating to
      // the review must not ask the author to confirm losing edits that were just saved.
      if (isContext) {
        if (saved.digest == null) { showChecks(); return; }
        if (onReview) guard.allow(() => onReview(saved));
      }
      else setPublishDraft(saved);
    } catch { setOperationError('The review could not be opened. Your draft is retained; retry without changing its origin.'); }
    finally { setPreparing(false); }
  };
  const compareLatest = async () => {
    setPreparing(true);
    try {
      const saved = await session.flush();
      if (saved) guard.allow(() => navigate(`${paths.dashboard.skills.compare(skill.id)}?from=draft&to=${skill.latestVersion}`));
    } finally { setPreparing(false); }
  };
  const discardDraft = async () => {
    if (saving) return;
    setPreparing(true);
    try {
      if (isContext) await resourceApi.discardDraft({ revision: session.revision });
      else await legacyDiscard.mutateAsync({ revision: session.revision });
      enqueueSnackbar('Draft discarded.', { variant: 'success' });
      guard.allow(() => navigate(detailPath));
    } catch (error) {
      // A newer save from another tab wins: nothing was discarded, so resolve it like a save conflict.
      if (!isContext && getSkillErrorCode(error) === 'draft_conflict') { setDiscardOpen(false); setDiscardConflict(true); setConflictOpen(true); }
      else enqueueSnackbar("Couldn't discard the draft. Your edits are still here.", { variant: 'error' });
    }
    finally { setPreparing(false); }
  };
  // resume: Retry after the checkpoint cap refused this deletion. That refusal is definite, so once its
  // retained checkpoint succeeds the deletion is applied, unless the author has typed since it was first tried.
  const deleteFile = async (path, { resume = false } = {}) => {
    if (locked || path === root || !session.files.some((item) => item.path === path) || (isContext && contextReadOnly(path))) return;
    if (isContext && !resourceApi.checkpointDraft) { setOperationError('Recovery checkpoints are unavailable. No file was deleted.'); return; }
    setPreparing(true); setOperationError(null);
    try {
      if (resourceApi?.checkpointDraft) {
        let sequence;
        const saved = await session.mutateDraft(async (draft) => {
          if (!/^sha256:[a-f0-9]{64}$/.test(draft.recoveryDigest || '')) throw new Error('Recovery identity unavailable');
          if (deletionCheckpoint.current?.path && deletionCheckpoint.current.path !== path) throw new Error('Recover the original deletion checkpoint first.');
          if (!deletionCheckpoint.current) {
            deletionCheckpoint.current = { path, idempotencyKey: crypto.randomUUID(), input: { revision: draft.revision, expectedDigest: draft.recoveryDigest, reason: 'deletion', suspend: false } };
            deletionSequence.current = latestSession.current.editSequence;
          }
          const retained = deletionCheckpoint.current;
          sequence = latestSession.current.editSequence;
          await resourceApi.checkpointDraft(retained.input, { idempotencyKey: retained.idempotencyKey });
          deletionCheckpoint.current = null;
          if (draft.revision !== retained.input.revision || draft.recoveryDigest !== retained.input.expectedDigest) throw new Error('Checkpoint recovered, but the draft changed. Review deletion again.');
          return draft;
        }, { operationKey: `${DELETION_OPERATION}${path}` });
        const expectedSequence = resume ? deletionSequence.current : sequence;
        if (!saved || latestSession.current.editSequence !== expectedSequence) { setOperationError('Deletion was not applied. Preserve the latest edits and retry the recovery checkpoint.'); return; }
      }
      session.edit(latestSession.current.files.filter((item) => item.path !== path));
      if (selectedPath === path) setSelectedPath(root);
    } catch { setOperationError('The recovery checkpoint could not be confirmed. No file was deleted.'); }
    finally { setPreparing(false); }
  };
  const changeContent = (content) => {
    if (!fileReadOnly && ownedFile) session.edit(session.files.map((item) => item.path === ownedFile.path ? { ...item, content } : item));
  };
  const refreshConflict = async () => {
    setOperationError(null);
    try {
      const result = await refetchDraft();
      if (result.isError) throw result.error;
      setServerDraft(result.data);
    } catch { setOperationError('Could not load the current server draft. Your local edits are retained.'); }
  };
  let saveLabel = 'Saved';
  if (session.status === 'conflict') saveLabel = 'Conflict';
  else if (session.status === 'error') saveLabel = "Couldn't save";
  else if (session.dirty || saving) saveLabel = 'Saving…';
  else if (session.revision === 0) saveLabel = 'Not saved yet';

  // One status slot at the left of the actions: the save state, or why Publish waits. It keeps its width so the buttons never move.
  const showLabel = hasEdited || session.status === 'error' || session.status === 'conflict';
  // The 429 tells the author to save or delete a checkpoint; show their checkpoints for this draft.
  const checkpointCap = session.status === 'error' && isCheckpointCapError(session.error);
  // A file deletion whose recovery checkpoint hit the cap is still held by the session; Retry resumes it.
  const retainedKey = session.retainedOperationKey;
  const heldDeletion = retainedKey?.startsWith(DELETION_OPERATION) ? retainedKey.slice(DELETION_OPERATION.length) : null;
  const cappedDeletion = checkpointCap && session.mutationError ? heldDeletion : null;
  const waitingForChecks = !isContext && !validation.current && !validation.error && !(showLabel && saveLabel !== 'Saved');

  if (migrationRecovery) return <J1MigrationDraftRecovery skill={skill} session={session}
    onPreserved={() => guard.allow(() => navigate(paths.dashboard.skills.root, location.state?.reopenMigration ? { state: { reopenMigration: location.state.reopenMigration } } : undefined))} />;

  const linkCount = session.resolvedLock?.links?.length || 0;
  const detailsNotes = [proposedLinksPending && 'Proposed skills need review', stale && `Latest is v${skill.latestVersion}`, session.mutationError && 'An update needs a retry'].filter(Boolean);

  return <Stack spacing={2} data-slot="editor-session" sx={{ flex: { xs: '1 0 auto', md: '1 1 0%' }, minHeight: 0, ...(isContext ? { overflowY: { md: 'auto' }, px: { md: 0.5 }, mx: { md: -0.5 } } : {}) }}>
    <ObjectHeader title={skill.name}
      crumbs={[{ label: isContext ? 'Agent contexts' : 'Skills', to: isContext ? paths.dashboard.skills.contexts : paths.dashboard.skills.root }, { label: skill.name, to: detailPath }, { label: 'Draft' }]}
      purpose={isContext ? `${session.baseVersion == null ? 'New context' : `Based on v${session.baseVersion}`} · ${session.resolvedLock?.links?.length || 0} linked skill${session.resolvedLock?.links?.length === 1 ? '' : 's'}` : session.baseVersion === null ? 'New skill' : `Draft based on v${session.baseVersion}`}
      actions={<Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap', justifyContent: { xs: 'flex-start', sm: 'flex-end' }, alignItems: 'center' }}>
        {/* The status slot holds its width from sm up so the buttons never move; on a phone it takes no room until it has something to say. */}
        <Box data-slot="editor-status" sx={{ minWidth: { sm: 120 }, flexShrink: 0, textAlign: { xs: 'left', sm: 'right' }, order: { xs: -2, sm: 0 }, '&:empty': { display: { xs: 'none', sm: 'block' } } }}>
          {showLabel && saveLabel !== 'Saved' ? <Typography role="status" variant="s3" color="text.secondary">{saveLabel}</Typography>
            : waitingForChecks ? <ActionReason id="editor-publish-reason" reason="Waiting for checks…" sx={{ flexBasis: 'auto' }} />
            : showLabel ? <Typography role="status" variant="s3" color="text.secondary">{saveLabel}</Typography> : null}
        </Box>
        {session.status === 'error' && <Button size="small" disabled={cappedDeletion ? locked : Boolean(session.mutationError)} onClick={() => (cappedDeletion ? deleteFile(cappedDeletion, { resume: true }) : session.save())}>Retry</Button>}
        {session.status === 'conflict' && <Button size="small" onClick={() => setConflictOpen(true)}>Resolve conflict</Button>}
        {!isContext && assistOn && <Box sx={{ display: { xs: 'none', sm: 'block' } }}><Tooltip title={!skill.permissions?.canRunTests ? 'You need test permissions to use AI assistance.' : locked ? 'Finish the current review first.' : ''}><span><Button variant="outlined" disabled={locked || !skill.permissions?.canRunTests} onClick={() => openAssist('draft')}>Draft with AI</Button></span></Tooltip></Box>}
        <Button sx={{ display: { xs: "none", sm: "inline-flex" } }} variant="outlined" disabled={locked || saving} onClick={() => setDiscardOpen(true)}>Discard draft</Button>
        <Button aria-describedby={waitingForChecks ? "editor-publish-reason" : undefined} variant="contained" color="primary" disabled={locked || publishPending || incomplete || session.status === 'conflict' || session.status === 'error' || (isContext && !onReview)} sx={{ order: { xs: -1, sm: 0 } }} onClick={startPublish}>{isContext ? 'Continue to publish' : 'Publish'}</Button>
        <IconButton aria-label="Draft actions" sx={{ display: { xs: 'inline-flex', sm: 'none' } }} onClick={(event) => setActionAnchor(event.currentTarget)}><Iconify icon="solar:menu-dots-bold" /></IconButton>
        <Menu anchorEl={actionAnchor} open={Boolean(actionAnchor)} onClose={() => setActionAnchor(null)}>
          {!isContext && assistOn && <MenuItem disabled={locked || !skill.permissions?.canRunTests} onClick={() => { setActionAnchor(null); openAssist('draft'); }}>Draft with AI</MenuItem>}
          <MenuItem disabled={locked || saving} onClick={() => { setActionAnchor(null); setDiscardOpen(true); }}>Discard draft</MenuItem>
        </Menu>
      </Box>} sx={{ flexWrap: 'wrap', rowGap: 1.5, flexShrink: 0 }} />
    {operationError && <Alert severity="error">{operationError}</Alert>}
    {checkpointCap && <CheckpointCapPanel kind={kind} resourceId={skill.id} scopeKey={scopeKey} refused={session.mutationError && session.retainedOperationSaved ? 'checkpoint' : 'save'} />}
    {incomplete && <Alert severity="warning" sx={{ flexShrink: 0 }} action={<Button color="inherit" onClick={showChecks}>View checks</Button>}>Fix the errors in Checks before continuing to publish.</Alert>}
    {stale && <Alert severity="warning" sx={{ flexShrink: 0 }} action={!isContext ? <Button color="inherit" disabled={locked || saving || session.status === 'conflict'} onClick={compareLatest}>Compare</Button>
      : !detailsOpen && <Button color="inherit" disabled={!previewHead || Boolean(session.mutationError)} onClick={() => { setDetailsOpen(true); setCompareRequest((count) => count + 1); }}>Compare with latest version</Button>}>
      {isContext ? `The content origin remains v${session.baseVersion}. Latest is v${skill.latestVersion}; review it separately without copying its files.` : `v${skill.latestVersion} was published after you started. Compare your saved draft with the latest version before publishing.`}
    </Alert>}
    {isContext && <Box data-slot="context-details" sx={{ flexShrink: 0, minWidth: 0, border: 1, borderColor: 'divider', borderRadius: 1 }}>
      <Stack direction="row" alignItems="center" flexWrap="wrap" columnGap={1} rowGap={0.5} sx={{ px: 1, py: 0.5, minWidth: 0 }}>
        <Button size="small" aria-expanded={detailsOpen} aria-controls="context-details-panel" onClick={() => setDetailsOpen((open) => !open)} sx={{ flexShrink: 0 }}
          startIcon={<Iconify icon={detailsOpen ? 'solar:alt-arrow-down-linear' : 'solar:alt-arrow-right-linear'} width={16} />}>Linked skills and settings</Button>
        <Typography variant="s3" color="text.secondary" noWrap sx={{ flexShrink: 0 }}>{linkCount} linked skill{linkCount === 1 ? '' : 's'}</Typography>
        {/* The purpose is one line, so it is edited in the summary row itself: changing it never opens the
            panel or takes room from the editor. It is versioned with the instructions and accepted skills. */}
        <TextField label="Context purpose" size="small" value={session.description ?? session.contextSpec?.description ?? ''} placeholder="No purpose yet" onChange={(event) => session.editFields({ description: event.target.value })} disabled={locked} inputProps={{ maxLength: 1024, title: 'Versioned with the standing instructions and accepted skills.' }} sx={{ flex: '1 1 240px', minWidth: 0, my: 0.5 }} />
        {detailsNotes.length > 0 && <Typography variant="s3" color="status.warning.fg" sx={{ flexShrink: 0, display: { xs: 'none', sm: 'block' } }}>{detailsNotes.join(' · ')}</Typography>}
      </Stack>
      {/* Collapsed means hidden, not unmounted: the links and head review keep their previews and acknowledgments. */}
      <Box id="context-details-panel" role="region" aria-label="Linked skills and settings" hidden={!detailsOpen} sx={{ px: 1.5, pb: 1.5 }}>
        <Stack spacing={2} sx={{ minWidth: 0 }}>
          {detailsNotes.length > 0 && <Typography variant="s3" color="status.warning.fg" sx={{ display: { xs: 'block', sm: 'none' } }}>{detailsNotes.join(' · ')}</Typography>}
          <ContextLinksPanel scopeKey={scopeKey} session={session} availableSkills={contextControls.availableSkills} upstream={contextControls.upstream} onPreview={contextControls.previewDependencies} onApply={contextControls.applyDependencies} proposedLinks={contextControls.proposedLinks} readOnly={locked} />
          <HotfixHeadReview scopeKey={scopeKey} session={session} compareRequest={compareRequest} onPreview={previewHead} onAcknowledge={locked ? undefined : contextControls.acknowledgeHead} />
        </Stack>
      </Box>
    </Box>}
    {/* Underline tabs pick the panel; the pill control below stays for Document, Source and Preview, so two identical controls never stack. */}
    <CustomTabs value={mobilePanel} onChange={(_, value) => setMobilePanel(value)} aria-label="Editor panels" sx={{ display: { xs: 'flex', md: 'none' }, flexShrink: 0 }}><Tab value="files" label="Files" /><Tab value="editor" label="Editor" /><Tab value="review" label="Checks and tests" /></CustomTabs>
    <Box data-slot="editor-grid" sx={{ display: 'grid', flex: 1, minHeight: 0, gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: '200px minmax(0, 1fr)', lg: '200px minmax(0, 1fr) 280px' }, gridTemplateRows: { xs: 'minmax(400px, 1fr)', md: 'minmax(0, 1fr) auto', lg: 'minmax(0, 1fr)' }, gap: 3, ...(isContext ? contextGridSx : {}) }}>
      <Box sx={{ display: { xs: mobilePanel === 'files' ? 'block' : 'none', md: 'block' }, minWidth: 0, minHeight: 0, overflowY: 'auto' }}>
        <FileTree files={files} pinned={[root]} protectedPaths={missingRoot ? [] : [root]} {...(isContext ? { generatedFolders: ['.futureagi'], collapsedFolders: ['skills'] } : {})} maxFiles={limits.MAX_FILES} isPathReadOnly={reservedPath} selectedPath={selectedPath} onSelect={(path) => { openFile(path); setMobilePanel('editor'); }} readOnly={locked}
          onCreate={createFile}
          onRename={(from, to) => {
            // Retry deletes the held path; a renamed file would leave that deletion with nothing to apply.
            if (!locked && from === cappedDeletion) { setOperationError('This file cannot be renamed until its deletion finishes. Your edits are still here.'); return; }
            if (locked || from === root || (reservedPath(from) || reservedPath(to)) || !session.files.some((item) => item.path === from) || files.some((item) => item.path.toLowerCase() === to.toLowerCase())) return;
            session.edit(session.files.map((item) => item.path === from ? { ...item, path: to } : item)); setSelectedPath(to);
          }} onDelete={deleteFile} />
      </Box>
      {/* The Document form keeps 4px of room for focus rings inside its panel (Source and Preview have none); pull that panel out by the same 4px so labels and fields sit on the 16px gutter with the tabs above. */}
      <Stack spacing={1.5} sx={{ display: { xs: mobilePanel === 'editor' ? 'flex' : 'none', md: 'flex' }, minWidth: 0, minHeight: 0, '& [id$="-document-panel"]': { mx: -0.5 } }}>
        {linked && <Alert severity="info">Linked or generated content is read-only. Only the current saved draft revision is shown.</Alert>}
        {missingRoot && <Alert severity="info" sx={{ flexShrink: 0 }} action={<Button color="inherit" disabled={locked || !canAddRoot} onClick={() => createFile(root)}>Add AGENTS.md</Button>}>
          {files.length < limits.MAX_FILES ? 'This draft has no AGENTS.md, the file for your standing instructions.' : 'This draft has no AGENTS.md and is at the file limit. Remove a file to add it.'}
        </Alert>}
        {!file && !(missingRoot && selectedPath === root) && (readOnlyFileQuery?.error ? <ErrorState title="File unavailable" onRetry={readOnlyFileQuery.refetch} /> : linked ? <ContentSkeleton label="Loading the saved context file" /> : <Alert severity="info">Select a file in this draft.</Alert>)}
        {isMarkdown && file.path !== 'SKILL.md' && <SegmentedTabs value={mode} onChange={(_, value) => setMode(value)} aria-label="Markdown view" sx={{ flexShrink: 0 }}><Tab value="edit" label={fileReadOnly ? 'Source' : 'Edit'} /><Tab value="preview" label="Preview" /></SegmentedTabs>}
        {file?.path === 'SKILL.md' && <SkillDocumentEditor file={file} target={target} readOnly={fileReadOnly} onOpenPath={openFile} onChange={changeContent} />}
        {file && file.path !== 'SKILL.md' && (isMarkdown && mode === 'preview' ? <Box sx={{ flex: 1, minHeight: 0, overflowY: 'auto' }}><SkillMarkdownPreview literal={isContext} content={file.content} currentPath={file.path} onOpenPath={openFile} /></Box> : <SkillFileEditor key={file.path} file={file} target={target} readOnly={fileReadOnly} onChange={changeContent} {...(isContext ? { minHeight: contextEditorLayout.editorFloor } : {})} />)}
      </Stack>
      <Box sx={{ display: { xs: mobilePanel === 'review' ? 'block' : 'none', md: 'block' }, minWidth: 0, minHeight: 0, overflowY: 'auto', maxHeight: { md: 200, lg: 'none' }, gridColumn: { md: '1 / -1', lg: 'auto' } }}>
        <SegmentedTabs value={panel} onChange={(_, value) => setPanel(value)} aria-label="Draft review panels"><Tab value="checks" label="Checks" /><Tab value="tests" label="Tests" disabled={isContext && !contextControls.renderTests} /></SegmentedTabs>
        <Box sx={{ pt: 1.5 }} hidden={panel !== 'checks'}>{isContext ? <Stack spacing={1}>
          <Typography variant="s3">Checks cover the saved context, including its linked skills.</Typography>
          {session.dirty ? <Alert severity="info">For earlier content. Save and review the complete context again.</Alert> : session.checks ? <ChecksList checks={session.checks} onSelect={(check) => openFile(check.path, check.line)} dense /> : <Alert severity="info">Compiled checks are unavailable. Review is required before publication.</Alert>}
        </Stack> : <DraftChecksPanel validation={validation} files={session.files} onSelect={(check) => openFile(check.path, check.line)} />}</Box>
        <Box sx={{ pt: 1.5 }} hidden={panel !== 'tests'}>{isContext ? contextControls.renderTests?.({ session, onSave: session.flush, onOpenFile: openFile }) : <EditorTestsPanel skill={skill} draft={session} isDirty={session.dirty} onSave={session.flush} onOpenFile={openFile} onImproveSelection={options.data?.assistEnabled ? (selection) => openAssist('description', selection) : undefined} onReviseFailures={assistOn ? (selection) => openAssist('revise', selection) : undefined} />}</Box>
      </Box>
    </Box>
    {assistKind && !publishDraft && <Stack spacing={1.5}><Box><Button size="small" onClick={closeAssist}>Close assistance</Button></Box><AssistPanel skill={skill} draft={session} kind={assistKind} sourceRunId={sourceRunId} caseIds={assistKind === 'revise' ? failingCaseIds : undefined} isDirty={session.dirty} onSave={session.flush} onApplied={session.reload} /></Stack>}
    {isContext && conflictOpen ? <Stack spacing={1.5}>
      <Button onClick={refreshConflict}>Load current server draft</Button>
      <RecoverableDraftChanges scopeKey={scopeKey} session={session} baseFiles={contextControls.baseFiles} serverDraft={serverDraft} onReload={(draft) => { session.reload(draft); setConflictOpen(false); }} />
    </Stack> : !isContext && <DraftConflictDialog open={conflictOpen} onClose={() => { setConflictOpen(false); setDiscardConflict(false); }} refetch={refetchDraft}
      description={discardConflict ? "Another tab saved a newer draft, so nothing was discarded. Reload the server draft, or replace it with your files using its current revision." : undefined} onOverwrite={session.save} onReload={(draft) => { if (draft) session.reload(draft); else guard.allow(() => navigate(detailPath)); }} />}
    <ConfirmDialog open={discardOpen} onClose={() => { if (!preparing && !legacyDiscard.isPending) setDiscardOpen(false); }} closeDisabled={preparing || legacyDiscard.isPending} title="Discard draft?" content="This removes your saved draft and unsaved edits. Published versions and labels will not change." action={<Button variant="contained" color="error" disabled={saving || preparing || legacyDiscard.isPending} onClick={discardDraft}>Discard draft</Button>} />
    <ConfirmDialog open={guard.blocked} onClose={guard.cancel} title="Leave with unsaved changes?" content="Your latest edits have not been saved. Stay to save them, or leave without those changes." action={<Button variant="contained" color="error" onClick={guard.proceed}>Leave without saving</Button>} />
    {publishDraft && !isContext && <PublishDialog open onClose={() => setPublishDraft(null)} onDraftChange={session.reload} skill={skill} draft={publishDraft} />}
  </Stack>;
}

const propTypes = {
  skill: PropTypes.shape({ id: PropTypes.string.isRequired, name: PropTypes.string.isRequired, latestVersion: PropTypes.number, permissions: PropTypes.object }).isRequired,
  initialDraft: PropTypes.shape({ files: PropTypes.array.isRequired, note: PropTypes.string.isRequired, revision: PropTypes.number.isRequired, baseVersion: PropTypes.number, contextSpec: PropTypes.shape({ links: PropTypes.array }) }).isRequired,
  refetchDraft: PropTypes.func.isRequired, kind: PropTypes.oneOf(['skill', 'agent_context']), resourceApi: PropTypes.object,
  scopeKey: PropTypes.string, contextControls: PropTypes.object, readOnlyFiles: PropTypes.array,
  readOnlyFileQuery: PropTypes.object, onSelectReadOnlyFile: PropTypes.func, onDraftRevisionChange: PropTypes.func, onReview: PropTypes.func,
};
EditorSession.propTypes = propTypes;

export default function SkillEditorSession(props) {
  if (props.kind === 'agent_context' && (!props.scopeKey || !props.resourceApi?.saveDraft || !props.resourceApi?.saveInput || !props.resourceApi?.discardDraft)) return <ErrorState title="Context authoring unavailable" detail="A scoped context API is required. Legacy skill operations cannot edit an agent context." />;
  return <EditorSession key={`${props.scopeKey || ''}:${props.kind || 'skill'}:${props.skill.id}`} {...props} />;
}
SkillEditorSession.propTypes = propTypes;
