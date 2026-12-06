import { useRef, useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Checkbox, FormControlLabel, MenuItem, Stack, TextField, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { AuthoringError, FileChanges, useAuthoringOperation, useExpired } from "./HotfixHeadReview";

// Intent: preserve an author's work before switching or restoring; compare rather than merge.
// Hierarchy: local/server identity, export, then explicit checkpoint choice.
// Palette/depth/surfaces: neutral paper/divider, warning only for replacement.
// Typography/spacing: shared m3/s1/s3 and 4px rhythm with 12px groups.
function difference(before, after) {
  const old = new Map(before.map((file) => [file.path, file.content]));
  const next = new Map(after.map((file) => [file.path, file.content]));
  return [...new Set([...old.keys(), ...next.keys()])].map((path) => ({
    path, fromText: old.get(path), toText: next.get(path),
    status: !old.has(path) ? "added" : !next.has(path) ? "removed" : old.get(path) === next.get(path) ? "unchanged" : "modified",
  }));
}

function Recovery({ scopeKey, session, baseFiles, serverDraft, checkpoints = [], onSuspend, onRestore, onDeleteCheckpoint, onPreserved, onReload, hasLiveDraft = true, targetVersion }) {
  const [comparison, setComparison] = useState("base");
  const [confirmed, setConfirmed] = useState(false);
  const [selected, setSelected] = useState("");
  const [exportedSequence, setExportedSequence] = useState(null);
  const exported = exportedSequence !== null && exportedSequence === session.editSequence;
  const operation = useAuthoringOperation(scopeKey);
  const latestSession = useRef(session);
  latestSession.current = session;
  const [newerEdits, setNewerEdits] = useState(false);
  const suspension = useRef(null);
  const removal = useAuthoringOperation(scopeKey);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const checkpoint = checkpoints.find((item) => item.id === selected);
  const expired = useExpired(checkpoint?.expiresAt);
  // A deleted checkpoint keeps its expiry but no longer has a payload to restore.
  const deleted = !expired && checkpoint?.payloadExpired === true;
  const restoreInput = { checkpointId: checkpoint?.id, revision: session.revision, expectedDigest: checkpoint?.digest };
  const restoreExpired = (expired || deleted) && !operation.canRetry(restoreInput);
  const exportLocal = () => {
    const data = { schema: 1, baseVersion: session.baseVersion, revision: session.revision, files: session.files, note: session.note, description: session.description, contextSpec: session.contextSpec, resolvedLock: session.resolvedLock };
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url; link.download = "unsent-draft.json";
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
    setExportedSequence(session.editSequence);
  };
  const preserve = async () => {
    if (!confirmed) return;
    const result = await operation.run(async (_, options) => {
      if (!suspension.current) {
        const saved = await session.flush();
        if (!saved) throw Object.assign(new Error("Save conflict"), { code: "draft_conflict" });
        // Never use the compiled digest as the recovery identity. The latter
        // also binds note, origin, provenance, purpose and accepted links.
        if (!/^sha256:[a-f0-9]{64}$/.test(saved.recoveryDigest || '')) throw new Error("The recovery identity is unavailable. Export your edits instead; compiled content is not a checkpoint identity.");
        suspension.current = {
          sequence: latestSession.current.editSequence,
          input: { revision: saved.revision, expectedDigest: saved.recoveryDigest, reason: "switch" },
        };
      }
      // A lost response may mean the live draft was already suspended. Retry
      // the recorded request, not another save against that tombstone.
      return onSuspend(suspension.current.input, options);
    }, { action: "suspend" });
    if (result) {
      if (latestSession.current.editSequence !== suspension.current.sequence || latestSession.current.revision !== suspension.current.input.revision) setNewerEdits(true);
      else onPreserved?.(result);
    }
  };
  const restore = async () => {
    if (!checkpoint || restoreExpired || hasLiveDraft || !confirmed) return;
    const sequence = latestSession.current.editSequence;
    const revision = latestSession.current.revision;
    const result = await operation.run(onRestore, restoreInput);
    if (result) {
      if (latestSession.current.editSequence !== sequence || latestSession.current.revision !== revision) setNewerEdits(true);
      else { session.reload(result); onPreserved?.(result); }
    }
  };
  const removeCheckpoint = async () => {
    setDeleteOpen(false);
    if (!checkpoint || !onDeleteCheckpoint) return;
    const result = await removal.run(onDeleteCheckpoint, { checkpointId: checkpoint.id }, { retainUnknown: false });
    if (result) { setSelected(""); setConfirmed(false); }
  };
  return <Stack spacing={1.5} sx={{ minWidth: 0 }}>
    <Typography variant="m3" component="h2">Preserve your draft</Typography>
    <Typography variant="s1">Your local r{session.revision} · server {serverDraft ? `r${serverDraft.revision}` : "not loaded"}. No automatic merge or overwrite.</Typography>
    <AuthoringError error={operation.error} />
    {newerEdits && <Alert severity="warning">The saved recovery operation completed, but newer local edits remain here. Download those edits before switching or reloading; this view did not replace them.</Alert>}
    <Button variant="outlined" onClick={exportLocal}>Download unsent edits</Button>
    {exported && <Typography variant="s3" role="status">Download requested. Keep the private export before leaving this draft.</Typography>}
    <TextField select size="small" label="Compare local changes with" value={comparison} onChange={(event) => setComparison(event.target.value)}>
      <MenuItem value="base">Content origin</MenuItem>
      <MenuItem value="server" disabled={!serverDraft}>Current server draft</MenuItem>
    </TextField>
    <FileChanges files={Array.isArray(comparison === 'base' ? baseFiles : serverDraft?.files) ? difference(comparison === 'base' ? baseFiles : serverDraft.files, session.files) : null} beforeTitle={comparison === "base" ? "Origin" : "Server"} afterTitle="Local" />
    {serverDraft && <Button variant="outlined" disabled={!exported || operation.pending || !onReload} onClick={() => onReload(serverDraft)}>Use server draft after export</Button>}
    {hasLiveDraft ? <>
      <Alert severity="warning">{targetVersion ? `Editing viewed v${targetVersion} requires suspending this draft first. ` : ""}A private checkpoint retains the saved files and accepted links until its expiry. Nothing is published.</Alert>
      <FormControlLabel control={<Checkbox checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} disabled={operation.pending} />} label="Save a recovery checkpoint and suspend my current draft." />
      <Button variant="contained" color="primary" onClick={preserve} disabled={!confirmed || !onSuspend || operation.pending}>Preserve and suspend draft</Button>
    </> : <>
      <TextField select size="small" label="Recovery checkpoint" value={selected} onChange={(event) => { setSelected(event.target.value); setConfirmed(false); }}>
        <MenuItem value="">Select a checkpoint</MenuItem>
        {checkpoints.map((item) => <MenuItem key={item.id} value={item.id}>r{item.draftRevision} · {item.reason}</MenuItem>)}
      </TextField>
      {!checkpoints.length && <Typography variant="s3">No retained private checkpoints.</Typography>}
      {checkpoint && <Box>
        <Typography variant="s3">Expires {checkpoint.expiresAt}</Typography>
        {expired && <Alert severity="warning">This checkpoint expired. It cannot replace your current state.</Alert>}
        {deleted && <Alert severity="info">This checkpoint was deleted or matched a saved version. It cannot replace your current state.</Alert>}
      </Box>}
      <FormControlLabel control={<Checkbox checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} disabled={restoreExpired || operation.pending} />} label="Restore this checkpoint as a new draft revision, without changing production." />
      <Button variant="contained" color="primary" onClick={restore} disabled={!checkpoint || restoreExpired || !confirmed || !onRestore || operation.pending}>Restore private checkpoint</Button>
      {onDeleteCheckpoint && <>
        <AuthoringError error={removal.error} />
        <Button variant="outlined" color="error" onClick={() => setDeleteOpen(true)} disabled={!checkpoint || expired || deleted || operation.pending || removal.pending}>Delete checkpoint</Button>
      </>}
      <ConfirmDialog open={deleteOpen && Boolean(checkpoint)} onClose={() => setDeleteOpen(false)} title="Delete checkpoint?"
        content={`Delete the r${checkpoint?.draftRevision} ${checkpoint?.reason} checkpoint? It cannot be restored afterwards. Your current draft and published versions do not change, and the freed slot lets you keep saving.`}
        action={<Button size="small" variant="contained" color="error" onClick={removeCheckpoint}>Delete</Button>} />
    </>}
  </Stack>;
}
Recovery.propTypes = { scopeKey: PropTypes.string.isRequired, session: PropTypes.object.isRequired, baseFiles: PropTypes.array, serverDraft: PropTypes.object, checkpoints: PropTypes.array, onSuspend: PropTypes.func, onRestore: PropTypes.func, onDeleteCheckpoint: PropTypes.func, onPreserved: PropTypes.func, onReload: PropTypes.func, hasLiveDraft: PropTypes.bool, targetVersion: PropTypes.number };
export default function RecoverableDraftChanges(props) { return <Recovery key={props.scopeKey} {...props} />; }
RecoverableDraftChanges.propTypes = Recovery.propTypes;
