import { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { getSkillErrorCode, operationStatus } from "src/api/skills/operation-errors";
import { useDeleteDraftCheckpoint, useDraftCheckpoints } from "src/api/skills/r3-intake";
import { AuthoringError, useAuthoringOperation } from "./HotfixHeadReview";

// Intent: a save, or the recovery checkpoint a change needs (refused="checkpoint"),
// hit the retained-checkpoint cap. Let the author free a slot by deleting one of
// their own checkpoints, then retry the refused work themselves.
// Hierarchy: why the save stopped, the deletable checkpoints, then a confirmed delete.
// Palette/surfaces: neutral divider panel, warning for the stopped save, error only for delete.
export function isCheckpointCapError(error) {
  if (getSkillErrorCode(error) !== "context_rate_limited") return false;
  const status = operationStatus(error);
  return status === undefined || status === 429;
}

const REFUSED = {
  save: "Your recovery checkpoints are full, so this draft was not saved.",
  checkpoint: "Your recovery checkpoints are full, so the recovery checkpoint for this change could not be taken and the change was not applied.",
};

export default function CheckpointCapPanel({ kind, resourceId, scopeKey = "", refused = "save" }) {
  const checkpoints = useDraftCheckpoints(kind, resourceId, { pageSize: 100 });
  const removal = useDeleteDraftCheckpoint(kind, resourceId);
  const operation = useAuthoringOperation(`${scopeKey}:${kind}:${resourceId}:checkpoint-cap`);
  const [target, setTarget] = useState(null);
  // The dialog keeps naming the last chosen checkpoint while it fades out.
  const [shown, setShown] = useState(null);
  const [removed, setRemoved] = useState([]);
  // Cleared payloads (deleted, superseded or expired) are neither deletable nor restorable.
  const rows = (checkpoints.data?.results || []).filter((item) => !item.payloadExpired && !removed.includes(item.id));
  const confirmDelete = async () => {
    const item = target;
    setTarget(null);
    if (!item) return;
    // The hook invalidates this draft's checkpoint query; the save is not retried here.
    const result = await operation.run((input) => removal.mutateAsync(input), { checkpointId: item.id }, { retainUnknown: false });
    if (result) setRemoved((ids) => [...ids, item.id]);
  };
  let list;
  if (checkpoints.isError) {
    list = <Alert severity="error" action={<Button color="inherit" onClick={() => checkpoints.refetch()}>Reload</Button>}>Your checkpoints could not be loaded. Your edits are still here.</Alert>;
  } else if (!checkpoints.data) {
    list = <Typography variant="s3" color="text.secondary">{checkpoints.isFetching ? "Loading your checkpoints…" : "Your checkpoints are unavailable here. Download your edits before leaving."}</Typography>;
  } else if (!rows.length) {
    list = <Typography variant="s3" color="text.secondary">No checkpoint can be deleted here.</Typography>;
  } else {
    list = <Stack component="ul" spacing={1} sx={{ m: 0, p: 0, listStyle: "none", minWidth: 0 }}>
      {rows.map((item) => <Box component="li" key={item.id} sx={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 1, minWidth: 0 }}>
        <Typography variant="s3" sx={{ overflowWrap: "anywhere" }}>r{item.draftRevision} · {item.reason} · expires {item.expiresAt}</Typography>
        <Button size="small" variant="outlined" color="error" aria-label={`Delete checkpoint r${item.draftRevision} ${item.reason}`} disabled={operation.pending} onClick={() => { setTarget(item); setShown(item); }}>Delete</Button>
      </Box>)}
    </Stack>;
  }
  return <Stack spacing={1.5} role="region" aria-label="Recovery checkpoints" data-slot="checkpoint-cap" sx={{ flexShrink: 0, minWidth: 0, border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
    <Alert severity="warning">{REFUSED[refused]} Your edits are still here. Delete a checkpoint you no longer need, then retry.</Alert>
    <AuthoringError error={operation.error} />
    {removed.length > 0 && <Typography variant="s3" role="status">Checkpoint deleted. Retry when you are ready.</Typography>}
    {list}
    <ConfirmDialog open={Boolean(target)} onClose={() => setTarget(null)} title="Delete checkpoint?"
      content={`Delete the r${shown?.draftRevision} ${shown?.reason} checkpoint? It cannot be restored afterwards. Your current edits and published versions do not change.`}
      action={<Button size="small" variant="contained" color="error" onClick={confirmDelete}>Delete checkpoint</Button>} />
  </Stack>;
}
CheckpointCapPanel.propTypes = {
  kind: PropTypes.oneOf(["skill", "agent_context"]).isRequired,
  resourceId: PropTypes.string.isRequired,
  scopeKey: PropTypes.string,
  refused: PropTypes.oneOf(["save", "checkpoint"]),
};
