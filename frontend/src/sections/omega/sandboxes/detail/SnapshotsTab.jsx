import React, { useEffect, useMemo, useRef, useState } from "react";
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
import { errorToShow } from "src/sections/omega/shared/omegaStates";

import {
  isMade,
  isSnapshotThere,
  isUnanswered,
  makeErrorText,
  snapshotTaken,
  useMakeOnce,
} from "../api/makeOnce";
import { useSandboxMutation, useSnapshots } from "../api/queries";
import useLinkNotice from "../components/useLinkNotice";
import SandboxErrorState from "../components/SandboxErrorState";
import SandboxIcon from "../components/SandboxIcon";
import { LoadingRows } from "../components/SessionGate";
import StatePanel from "../components/StatePanel";
import { formatDateTime, formatDuration, shortId, timeAgo } from "../lib/format";
import { isAgentComputer } from "../lib/agentComputer";
import { sandboxPath } from "../lib/links";
import { networkRefusalText } from "../lib/networkPolicy";
import { sandboxErrorText } from "../lib/offerCopy";
import { deletedLine, deleteEach, lateLine } from "../lib/oldSnapshots";
import { onlyPath, snapshotTitle } from "../lib/snapshotWhat";
import DeleteOldSnapshots from "./DeleteOldSnapshots";
import RestoreNetwork, { useRestoreNetwork } from "./RestoreNetwork";
import SnapshotTimelineSpine from "./SnapshotTimelineSpine";
import useStartOnce from "./useStartOnce";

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

function RestoreDialog({ sandbox, caps, snapshot, onClose }) {
  const navigate = useNavigate();
  const [name, setName] = useState(`${sandbox.name} (restored)`.slice(0, 120));
  const notify = useLinkNotice();
  const restore = useMakeOnce(
    (api, input, sent) => api.restore(sandbox.id, snapshot.id, input, sent),
    {
      isForm: true,
      onMade: (created, { here }) => {
        if (here) {
          onClose();
          navigate(sandboxPath(created.id));
        } else
          notify(`A snapshot of ${sandbox.name} is restored`, {
            link: "Open the new sandbox",
            to: sandboxPath(created.id),
            variant: "success",
          });
      },
    },
  );
  const content = useRef(null);
  const refusal = useRef(null);
  const network = useRestoreNetwork({
    sandbox,
    caps,
    error: restore.error,
    sending: restore.isPending,
  });
  // A button that is off while it sends, or a choice that goes away, takes the
  // keyboard's place with it: go on at the refusal, else at the first choice.
  const said = restore.error;
  const offered = network.choice?.choices.join() ?? "";
  const before = useRef({ said, offered });
  useEffect(() => {
    const { current } = before;
    before.current = { said, offered };
    const place = document.activeElement;
    const isLost =
      !place ||
      place === document.body ||
      place.disabled ||
      place.contains(content.current);
    if (!isLost) return;
    if (said && said !== current.said) refusal.current?.focus();
    else if (current.offered && offered && offered !== current.offered)
      content.current?.querySelector("[aria-pressed]")?.focus();
  }, [said, offered]);
  const submit = () =>
    restore.press({
      ...(name.trim() ? { name: name.trim() } : {}),
      ...network.body,
    });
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
      <DialogContent
        ref={content}
        sx={{ display: "flex", flexDirection: "column", gap: 2 }}
      >
        <Typography typography="s1" color="text.secondary">
          {snapshot.subpath
            ? `A restore of this snapshot gives back only ${onlyPath(snapshot)}. A new sandbox starts with that and no other files,`
            : "A new sandbox starts with this snapshot\u2019s files,"}{" "}
          {sandbox.name}&apos;s image and its limits.
          {` ${snapshot.statement}`}
        </Typography>
        <RestoreNetwork {...network} name={sandbox.name} />
        <TextField
          size="small"
          label="Name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          inputProps={{ maxLength: 120, "data-testid": "restore-name" }}
        />
        {restore.error && !network.refusalIsOld && (
          <Typography
            typography="s2"
            color={isMade(restore.error) ? "text.secondary" : "error.main"}
            ref={refusal}
            tabIndex={-1}
            sx={{ outline: "none" }}
            data-testid="restore-error"
          >
            {networkRefusalText(restore.error) ??
              makeErrorText(restore.error, {
                what: "The new sandbox",
                where: "the list of sandboxes",
              })}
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
          disabled={!network.ready}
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
  caps: PropTypes.object,
  snapshot: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};

function DeleteSnapshotDialog({ sandbox, snapshot, onClose, onDeleted }) {
  const { enqueueSnackbar } = useSnackbar();
  const remove = useSandboxMutation(
    (api) =>
      deleteEach([snapshot], {
        remove: () => api.deleteSnapshot(sandbox.id, snapshot.id),
        list: () => api.snapshots(sandbox.id),
      }),
    {
      onSuccess: (result) => {
        const { failed, unknown, late } = result;
        if (failed.length + unknown.length + late.length > 0) return;
        enqueueSnackbar(
          result.gone > 0 ? deletedLine(result) : "Snapshot deleted.",
          { variant: "success" },
        );
        onDeleted?.();
        onClose();
      },
    },
  );
  const start = useStartOnce(remove);
  const error = remove.data?.failed[0]?.error;
  // No answer, and no list either: it may be gone.
  const unsure = remove.data?.unknown[0]?.error;
  const isLate = remove.data?.late.length > 0;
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
          {snapshot.subpath && ` of only ${onlyPath(snapshot)}`}? This cannot be
          undone.
        </Typography>
        {(error || unsure || isLate) && (
          <Typography
            typography="s2"
            color="error.main"
            data-testid="snapshot-delete-error"
          >
            {unsure && "It is not known whether this snapshot was deleted. "}
            {isLate
              ? lateLine("This snapshot")
              : sandboxErrorText(error ?? unsure)}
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
          onClick={start}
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

export default function SnapshotsTab({ sandbox, caps }) {
  const { enqueueSnackbar } = useSnackbar();
  const snapshots = useSnapshots(sandbox.id, !sandbox.readOnly);
  const [restoring, setRestoring] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const take = useMakeOnce((api, _, sent) => api.snapshot(sandbox.id, sent), {
    subject: sandbox.id,
    isThere: (client, snapshot) =>
      isSnapshotThere(client, sandbox.id, snapshot),
    onMade: (snapshot, { again }) =>
      enqueueSnackbar(snapshotTaken(snapshot, again), {
        variant: again ? "info" : "success",
      }),
    onFailed: (error) =>
      enqueueSnackbar(
        makeErrorText(error, { what: "The snapshot", where: "this list" }),
        {
          variant: isMade(error)
            ? "info"
            : isUnanswered(error)
              ? "warning"
              : "error",
        },
      ),
  });
  const readError = errorToShow(snapshots);
  const statement = sandbox.provider?.snapshotStatement;
  // The server refuses one then.
  const noneWhileItRuns =
    sandbox.state === "active" && isAgentComputer(sandbox);
  const list = useMemo(
    () =>
      Array.isArray(snapshots.data)
        ? snapshots.data
        : (snapshots.data?.snapshots ?? []),
    [snapshots.data],
  );
  // One that has come into the list since the press is seen here.
  const listed = useRef(null);
  const { looked } = take;
  useEffect(() => {
    if (listed.current && list.some(({ id }) => !listed.current.has(id))) {
      listed.current = null;
      looked();
    }
  }, [list, looked]);
  const takeOne = () => {
    listed.current = new Set(list.map(({ id }) => id));
    take.press();
  };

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
              ? noneWhileItRuns
                ? "The computer of an agent can't be saved as a snapshot while it runs"
                : ""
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
              disabled={sandbox.state !== "active" || noneWhileItRuns}
              onClick={() => {
                takeOne();
              }}
              startIcon={<SandboxIcon name="camera" size={14} />}
              data-testid="snapshot-take"
            >
              Take snapshot
            </LoadingButton>
          </span>
        </Tooltip>
      </Box>
      {list.length > 0 && (
        <DeleteOldSnapshots sandbox={sandbox} snapshots={list} />
      )}
      {snapshots.isLoading && <LoadingRows rows={2} />}
      {readError && (
        <SandboxErrorState
          compact
          error={readError}
          onRetry={() => snapshots.refetch()}
        />
      )}
      {!snapshots.isLoading && !readError && (
        <SnapshotTimelineSpine snapshots={list} sandboxName={sandbox.name} />
      )}
      {!snapshots.isLoading && !readError && list.length === 0 && (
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
                  {snapshotTitle(snapshot)} · {timeAgo(snapshot.createdAt)}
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
          caps={caps}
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
    </Box>
  );
}

SnapshotsTab.propTypes = {
  sandbox: PropTypes.object.isRequired,
  caps: PropTypes.object,
};
