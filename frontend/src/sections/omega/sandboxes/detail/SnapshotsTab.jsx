import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";

import { ClosableDialog } from "src/components/custom-dialog";

import {
  isUnanswered,
  newIdempotencyKey,
  retryIdempotent,
  retryIdempotentDelay,
  useFormKey,
  useSandboxMutation,
  useSnapshots,
} from "../api/queries";
import SandboxErrorState from "../components/SandboxErrorState";
import SandboxIcon from "../components/SandboxIcon";
import { LoadingRows } from "../components/SessionGate";
import StatePanel from "../components/StatePanel";
import { formatDateTime, formatDuration, shortId, timeAgo } from "../lib/format";
import { sandboxPath } from "../lib/links";
import { sandboxErrorText } from "../lib/offerCopy";
import SnapshotTimelineSpine from "./SnapshotTimelineSpine";

const mono = { fontFamily: "monospace", fontSize: 11 };

function retentionLine(snapshot) {
  const parts = [];
  if (snapshot.mode === "full") parts.push("Memory + filesystem");
  else if (snapshot.mode === "filesystem") parts.push("Files only");
  const until = snapshot.expiresAt || snapshot.retainedUntil;
  if (until) {
    const exact = formatDateTime(until);
    if (exact && exact !== "—") parts.push(`Retained until ${exact}`);
  } else if (
    typeof snapshot.retentionSeconds === "number" &&
    snapshot.retentionSeconds > 0
  ) {
    parts.push(`Retention ${formatDuration(snapshot.retentionSeconds)}`);
  } else if (
    typeof snapshot.retentionDays === "number" &&
    snapshot.retentionDays > 0
  ) {
    parts.push(`Retained ${snapshot.retentionDays}d`);
  }
  return parts.length > 0 ? parts.join(" · ") : null;
}

export function selectSnapshotsToPrune(
  snapshots,
  { ttlDays, keepLastN },
  nowMs = Date.now(),
) {
  if (!Array.isArray(snapshots) || snapshots.length === 0) return [];
  const parsedTtl = Number(ttlDays);
  const hasTtl = Number.isFinite(parsedTtl) && parsedTtl > 0;
  const parsedKeep = Number(keepLastN);
  const hasKeep = Number.isInteger(parsedKeep) && parsedKeep > 0;
  if (!hasTtl && !hasKeep) return [];

  const sorted = [...snapshots].sort((a, b) => {
    const ta = Date.parse(a?.createdAt || "") || 0;
    const tb = Date.parse(b?.createdAt || "") || 0;
    return tb - ta;
  });
  const cutoffMs = hasTtl ? nowMs - parsedTtl * 24 * 60 * 60 * 1000 : null;
  const toDelete = [];
  sorted.forEach((snap, index) => {
    const createdMs = Date.parse(snap?.createdAt || "");
    const expiredByTtl =
      cutoffMs !== null && Number.isFinite(createdMs) && createdMs < cutoffMs;
    const excessByKeep = hasKeep && index >= parsedKeep;
    if (expiredByTtl || excessByKeep) {
      toDelete.push(snap);
    }
  });
  return toDelete;
}

function RestoreDialog({ sandbox, snapshot, onClose }) {
  const navigate = useNavigate();
  const [name, setName] = useState(`${sandbox.name} (restored)`.slice(0, 120));
  const key = useFormKey();
  const restore = useSandboxMutation(
    (api, { input, idempotencyKey }) =>
      api.restore(sandbox.id, snapshot.id, input, { idempotencyKey }),
    {
      retry: retryIdempotent,
      retryDelay: retryIdempotentDelay,
      onSuccess: (created) => {
        onClose();
        navigate(sandboxPath(created.id));
      },
      onError: (error) => key.failed(error),
    },
  );
  const submit = () => {
    const input = name.trim() ? { name: name.trim() } : {};
    restore.mutate({ input, idempotencyKey: key.next(input) });
  };
  return (
    <ClosableDialog
      open
      onClose={restore.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle sx={{ typography: "m3" }}>
        Restore as a new sandbox
      </DialogTitle>
      <DialogContent sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
        <Typography typography="s1" color="text.secondary">
          A new sandbox starts with this snapshot&apos;s files, {sandbox.name}
          &apos;s image and its limits.
          {` ${snapshot.statement}`}
        </Typography>
        <TextField
          size="small"
          label="Name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          inputProps={{ maxLength: 120, "data-testid": "restore-name" }}
        />
        {restore.error && (
          <Typography
            typography="s2"
            color="error.main"
            data-testid="restore-error"
          >
            {sandboxErrorText(restore.error)}
            {isUnanswered(restore.error) &&
              " The new sandbox may have been made all the same. Restore again with the same name to open it."}
          </Typography>
        )}
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={restore.isPending}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          loading={restore.isPending}
          onClick={submit}
          data-testid="restore-confirm"
        >
          Restore
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

RestoreDialog.propTypes = {
  sandbox: PropTypes.object.isRequired,
  snapshot: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};

function DeleteSnapshotDialog({ sandbox, snapshot, onClose, onDeleted }) {
  const { enqueueSnackbar } = useSnackbar();
  const remove = useSandboxMutation(
    (api) => api.deleteSnapshot(sandbox.id, snapshot.id),
    {
      onSuccess: () => {
        enqueueSnackbar("Snapshot deleted.", { variant: "success" });
        onDeleted?.();
        onClose();
      },
    },
  );
  return (
    <ClosableDialog
      open
      onClose={remove.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      data-testid="snapshot-delete-dialog"
    >
      <DialogTitle sx={{ typography: "m3" }}>Delete snapshot</DialogTitle>
      <DialogContent sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Typography typography="s1" color="text.secondary">
          Permanently delete snapshot{" "}
          <Box component="span" sx={mono}>
            {snapshot.id}
          </Box>
          ? This cannot be undone.
        </Typography>
        {remove.error && (
          <Typography
            typography="s2"
            color="error.main"
            data-testid="snapshot-delete-error"
          >
            {sandboxErrorText(remove.error)}
          </Typography>
        )}
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={remove.isPending}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          color="error"
          loading={remove.isPending}
          onClick={() => remove.mutate()}
          data-testid="snapshot-delete-confirm"
        >
          Delete
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

DeleteSnapshotDialog.propTypes = {
  sandbox: PropTypes.object.isRequired,
  snapshot: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onDeleted: PropTypes.func,
};

function PruneSnapshotsDialog({ sandbox, targets, onClose, onSettled }) {
  const { enqueueSnackbar } = useSnackbar();
  const count = targets.length;
  const prune = useSandboxMutation(
    async (api) => {
      for (const snap of targets) {
        await api.deleteSnapshot(sandbox.id, snap.id);
      }
      return targets.length;
    },
    {
      onSuccess: (deletedCount) => {
        enqueueSnackbar(
          `Pruned ${deletedCount} snapshot${deletedCount === 1 ? "" : "s"} by retention policy.`,
          { variant: "success" },
        );
        onSettled?.();
        onClose();
      },
      onError: (err) => {
        enqueueSnackbar(sandboxErrorText(err), { variant: "error" });
        // Always refetch on partial failure so already-deleted snapshots are not left stale.
        onSettled?.();
      },
    },
  );
  return (
    <ClosableDialog
      open
      onClose={prune.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      data-testid="snapshot-prune-dialog"
    >
      <DialogTitle sx={{ typography: "m3" }}>
        Prune {count} snapshot{count === 1 ? "" : "s"}
      </DialogTitle>
      <DialogContent sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Typography typography="s1" color="text.secondary">
          Permanently delete {count} snapshot{count === 1 ? "" : "s"} matching
          this retention policy? This cannot be undone.
        </Typography>
        {prune.error && (
          <Typography
            typography="s2"
            color="error.main"
            data-testid="snapshot-prune-error"
          >
            {sandboxErrorText(prune.error)}
          </Typography>
        )}
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={prune.isPending}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          color="error"
          loading={prune.isPending}
          onClick={() => prune.mutate()}
          data-testid="snapshot-prune-confirm"
        >
          Prune {count} snapshot{count === 1 ? "" : "s"}
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

PruneSnapshotsDialog.propTypes = {
  sandbox: PropTypes.object.isRequired,
  targets: PropTypes.array.isRequired,
  onClose: PropTypes.func.isRequired,
  onSettled: PropTypes.func,
};

export default function SnapshotsTab({ sandbox }) {
  const { enqueueSnackbar } = useSnackbar();
  const snapshots = useSnapshots(sandbox.id, !sandbox.readOnly);
  const [restoring, setRestoring] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const [pruningTargets, setPruningTargets] = useState(null);
  const [ttlDays, setTtlDays] = useState("");
  const [keepLastN, setKeepLastN] = useState("");
  const takeKey = useRef(null);
  const take = useSandboxMutation(
    (api) => api.snapshot(sandbox.id, { idempotencyKey: takeKey.current }),
    {
      retry: retryIdempotent,
      retryDelay: retryIdempotentDelay,
      onSuccess: () =>
        enqueueSnackbar("Snapshot taken", { variant: "success" }),
      onError: (error) => enqueueSnackbar(error.message, { variant: "error" }),
    },
  );
  const statement = sandbox.provider?.snapshotStatement;
  const list = Array.isArray(snapshots.data)
    ? snapshots.data
    : (snapshots.data?.snapshots ?? []);
  const pruneTargets = useMemo(
    () => selectSnapshotsToPrune(list, { ttlDays, keepLastN }),
    [list, ttlDays, keepLastN],
  );

  if (sandbox.readOnly) {
    return (
      <StatePanel
        compact
        icon="camera"
        title="Snapshots belong to the run"
        description="Sandboxes of agent runs are read-only here."
      />
    );
  }

  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}
      data-testid="snapshots-tab"
    >
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: { xs: "flex-start", sm: "center" },
          gap: 1.5,
          flexDirection: { xs: "column", sm: "row" },
        }}
      >
        <Box>
          <Typography typography="s1" fontWeight="fontWeightMedium">
            Snapshots
          </Typography>
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="snapshot-statement"
          >
            {statement}
          </Typography>
        </Box>
        <Tooltip
          title={
            sandbox.state === "active"
              ? ""
              : sandbox.state === "destroyed"
                ? "A deleted sandbox can't take snapshots. Retained snapshots can be restored as a new sandbox only before the original sandbox's lifetime expires."
                : "Resume the sandbox to take a snapshot"
          }
        >
          <span>
            <LoadingButton
              size="small"
              variant="outlined"
              color="inherit"
              loading={take.isPending}
              disabled={sandbox.state !== "active"}
              onClick={() => {
                takeKey.current = newIdempotencyKey();
                take.mutate();
              }}
              startIcon={<SandboxIcon name="camera" size={14} />}
              data-testid="snapshot-take"
            >
              Take snapshot
            </LoadingButton>
          </span>
        </Tooltip>
      </Box>
      <Box
        data-testid="snapshot-retention-panel"
        sx={{
          display: "flex",
          alignItems: { xs: "flex-start", sm: "center" },
          gap: 1.5,
          flexWrap: "wrap",
          p: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Typography typography="s2" color="text.secondary">
          Retention policy
        </Typography>
        <TextField
          size="small"
          type="number"
          label="TTL (days)"
          value={ttlDays}
          onChange={(event) => setTtlDays(event.target.value)}
          inputProps={{ min: 1, "data-testid": "snapshot-retention-ttl" }}
          sx={{ width: 120 }}
        />
        <TextField
          size="small"
          type="number"
          label="Keep last N"
          value={keepLastN}
          onChange={(event) => setKeepLastN(event.target.value)}
          inputProps={{ min: 1, "data-testid": "snapshot-retention-keep" }}
          sx={{ width: 130 }}
        />
        <Button
          size="small"
          variant="outlined"
          color="warning"
          disabled={pruneTargets.length === 0}
          onClick={() => setPruningTargets(pruneTargets)}
          data-testid="snapshot-retention-apply"
        >
          {pruneTargets.length > 0
            ? `Prune ${pruneTargets.length} snapshot${pruneTargets.length === 1 ? "" : "s"}`
            : "Prune by policy"}
        </Button>
      </Box>
      {snapshots.isLoading && <LoadingRows rows={2} />}
      {snapshots.error && (
        <SandboxErrorState
          compact
          error={snapshots.error}
          onRetry={() => snapshots.refetch()}
        />
      )}
      {!snapshots.isLoading && !snapshots.error && (
        <SnapshotTimelineSpine snapshots={list} sandboxName={sandbox.name} />
      )}
      {!snapshots.isLoading && !snapshots.error && list.length === 0 && (
        <StatePanel
          compact
          icon="camera"
          title="No snapshots yet"
          description="A snapshot saves this sandbox's files so you can restore them as a new sandbox."
        />
      )}
      {list.length > 0 && (
        <Box
          component="ul"
          sx={{
            listStyle: "none",
            m: 0,
            p: 0,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
          data-testid="snapshots-list"
        >
          {list.map((snapshot, index) => (
            <Box
              component="li"
              key={snapshot.id}
              data-testid="snapshot-row"
              sx={{
                px: 2,
                py: 1.5,
                display: "flex",
                alignItems: { xs: "flex-start", sm: "center" },
                justifyContent: "space-between",
                gap: 1.5,
                flexDirection: { xs: "column", sm: "row" },
                borderTop: index ? "1px solid" : "none",
                borderColor: "divider",
              }}
            >
              <Box sx={{ minWidth: 0 }}>
                <Typography
                  typography="s1"
                  title={formatDateTime(snapshot.createdAt)}
                >
                  Files snapshot · {timeAgo(snapshot.createdAt)}
                </Typography>
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ ...mono, overflowWrap: "anywhere" }}
                >
                  {snapshot.id} · content{" "}
                  {shortId(
                    snapshot.contentAddress.sha256 ||
                      snapshot.contentAddress.artifactId,
                    12,
                  )}
                </Typography>
                {retentionLine(snapshot) && (
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    data-testid="snapshot-retention"
                  >
                    {retentionLine(snapshot)}
                  </Typography>
                )}
              </Box>
              <Box sx={{ display: "flex", gap: 1, flexShrink: 0 }}>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  startIcon={<SandboxIcon name="restore" size={14} />}
                  onClick={() => setRestoring(snapshot)}
                  data-testid="snapshot-restore"
                >
                  Restore as new
                </Button>
                <Button
                  size="small"
                  variant="outlined"
                  color="error"
                  onClick={() => setDeleting(snapshot)}
                  data-testid="snapshot-delete"
                >
                  Delete
                </Button>
              </Box>
            </Box>
          ))}
        </Box>
      )}
      {restoring && (
        <RestoreDialog
          sandbox={sandbox}
          snapshot={restoring}
          onClose={() => setRestoring(null)}
        />
      )}
      {deleting && (
        <DeleteSnapshotDialog
          sandbox={sandbox}
          snapshot={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => snapshots.refetch()}
        />
      )}
      {pruningTargets && (
        <PruneSnapshotsDialog
          sandbox={sandbox}
          targets={pruningTargets}
          onClose={() => setPruningTargets(null)}
          onSettled={() => snapshots.refetch()}
        />
      )}
    </Box>
  );
}

SnapshotsTab.propTypes = { sandbox: PropTypes.object.isRequired };
