import React, { useCallback, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import { useWorkspace } from "src/contexts/WorkspaceContext";

import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { switchoverSentence } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import {
  deploymentKeys,
  newIdempotencyKey,
  retryIdempotent,
  useDeploymentMutation,
} from "../api/queries";
import DeployIcon from "../components/DeployIcon";
import { StatusChip } from "../components/StatusChip";
import {
  absoluteTime,
  actionLabel,
  isBusy,
  relativeTime,
  shortDigest,
} from "../lib/format";
import { computeRevisionDiff } from "../lib/revisionDiff";
import { ActionError } from "./actions";
import ReasonField from "./actions/ReasonField";

const mono = { fontFamily: "monospace", fontSize: 12 };

function RevisionDiffPanel({ diff }) {
  if (!diff) return null;
  const deltaText =
    diff.fileDelta === 0
      ? `${diff.targetFiles} files`
      : `${diff.targetFiles} files (${diff.fileDelta > 0 ? `+${diff.fileDelta}` : diff.fileDelta})`;

  return (
    <Box
      data-testid="revision-diff-panel"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.subtle",
      }}
    >
      <Typography typography="s2" fontWeight="fontWeightMedium" color="text.primary">
        Changes from live revision {diff.fromRevision} to revision {diff.toRevision}
      </Typography>
      {!diff.hasChanges ? (
        <Typography typography="s2" color="text.secondary">
          Bundle, variables, and secret references match the live revision.
        </Typography>
      ) : (
        <>
          <Typography typography="s2" color="text.secondary">
            Bundle:{" "}
            {diff.bundleChanged ? (
              <>
                <Box component="span" sx={mono}>
                  {shortDigest(diff.liveDigest)}
                </Box>{" "}
                -&gt;{" "}
                <Box component="span" sx={mono}>
                  {shortDigest(diff.targetDigest)}
                </Box>{" "}
                · {deltaText}
              </>
            ) : (
              <>unchanged ({deltaText})</>
            )}
          </Typography>
          {(diff.envAdded.length > 0 ||
            diff.envRemoved.length > 0 ||
            diff.envChanged.length > 0) && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
              {diff.envAdded.map((key) => (
                <Typography
                  key={`add-${key}`}
                  typography="s2"
                  sx={{ ...mono, color: "success.main" }}
                >
                  +{key}
                </Typography>
              ))}
              {diff.envChanged.map((key) => (
                <Typography
                  key={`chg-${key}`}
                  typography="s2"
                  sx={{ ...mono, color: "warning.main" }}
                >
                  ~{key}
                </Typography>
              ))}
              {diff.envRemoved.map((key) => (
                <Typography
                  key={`rem-${key}`}
                  typography="s2"
                  sx={{ ...mono, color: "error.main" }}
                >
                  -{key}
                </Typography>
              ))}
            </Box>
          )}
          {(diff.secretsAdded.length > 0 || diff.secretsRemoved.length > 0) && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
              {diff.secretsAdded.map((name) => (
                <Typography
                  key={`sadd-${name}`}
                  typography="s2"
                  sx={{ ...mono, color: "success.main" }}
                >
                  +secret:{name}
                </Typography>
              ))}
              {diff.secretsRemoved.map((name) => (
                <Typography
                  key={`srem-${name}`}
                  typography="s2"
                  sx={{ ...mono, color: "error.main" }}
                >
                  -secret:{name}
                </Typography>
              ))}
            </Box>
          )}
        </>
      )}
    </Box>
  );
}

RevisionDiffPanel.propTypes = {
  diff: PropTypes.object,
};

/** A revision can be served again only if it served before and is not serving now. */
// eslint-disable-next-line react-refresh/only-export-components
export const canRollBackTo = (deployment, revision) =>
  Boolean(revision.liveAt) &&
  revision.revision !== deployment.liveRevision &&
  deployment.liveRevision !== null &&
  !isBusy(deployment.status);

function RollbackDialog({ deployment, target, liveRevisionRecord, onClose }) {
  const { enqueueSnackbar } = useSnackbar();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";
  const noDowntime = useOmegaPart(OMEGA_PART.DEPLOY_NO_DOWNTIME);
  const [reason, setReason] = useState("");
  const diff = computeRevisionDiff(liveRevisionRecord, target);
  // One key per decision: a retried send replays EE's first answer, and an
  // edited reason is a new decision with a new key.
  const key = useRef(newIdempotencyKey("rollback"));
  const expected = useRef(deployment.liveRevision);
  const sent = useRef({});
  const refresh = useCallback(
    () =>
      queryClient.refetchQueries({
        queryKey: deploymentKeys.one(scope, deployment.id),
      }),
    [queryClient, scope, deployment.id],
  );
  const rollback = useDeploymentMutation(
    (api) =>
      api.rollback(deployment.id, target.revision, sent.current, {
        idempotencyKey: key.current,
      }),
    {
      retry: retryIdempotent,
      onSuccess: () => {
        enqueueSnackbar(`Rolling back to revision ${target.revision}`, {
          variant: "info",
        });
        onClose();
      },
    },
  );
  const submit = () => {
    const text = reason.trim();
    key.current = newIdempotencyKey("rollback");
    sent.current = {
      expectedRevision: expected.current,
      ...(text ? { reason: text } : {}),
    };
    rollback.mutate();
  };
  return (
    <ClosableDialog
      open
      onClose={rollback.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        Roll back to revision {target.revision}?
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography typography="s1" color="text.secondary">
          Revision {expected.current} is live now. Revision {target.revision}{" "}
          starts again with the bundle and settings it was deployed with.{" "}
          <span data-testid="switchover-note">
            {switchoverSentence(noDowntime, target.revision)}
          </span>{" "}
          If anything changed since you opened this, nothing happens.
        </Typography>
        <RevisionDiffPanel diff={diff} />
        <Box sx={{ pt: 0.5 }}>
          <ReasonField
            value={reason}
            onChange={(next) => {
              // An edited reason is a new decision: the failed send's error
              // (and its Try again with the old key) goes away.
              if (rollback.error) rollback.reset();
              setReason(next);
            }}
            disabled={rollback.isPending}
          />
        </Box>
        {rollback.error && (
          <ActionError
            error={rollback.error}
            kind="rollback"
            onRetry={() => rollback.mutate()}
            onRefresh={async () => {
              await refresh();
              onClose();
            }}
          />
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onClose}
          disabled={rollback.isPending}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="error"
          onClick={submit}
          disabled={rollback.isPending}
          data-testid="confirm-rollback"
        >
          {rollback.isPending
            ? "Rolling back…"
            : `Roll back to revision ${target.revision}`}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

RollbackDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  target: PropTypes.object.isRequired,
  liveRevisionRecord: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};

function RevisionRow({
  deployment,
  revision,
  liveRevisionRecord,
  diffOpen,
  onToggleDiff,
  onRollback,
}) {
  const env = Object.keys(revision.env || {});
  const canDiff =
    Boolean(liveRevisionRecord) &&
    revision.revision !== liveRevisionRecord.revision;
  const diff =
    canDiff && diffOpen
      ? computeRevisionDiff(liveRevisionRecord, revision)
      : null;

  return (
    <Box
      data-testid="revision-row"
      data-revision={revision.revision}
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        px: 2,
        py: 1.5,
        borderBottom: "1px solid",
        borderColor: "divider",
        "&:last-of-type": { borderBottom: 0 },
      }}
    >
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            md: "minmax(0, 1.2fr) minmax(0, 2fr) auto",
          },
          alignItems: "center",
          gap: { xs: 1, md: 2 },
        }}
      >
        <Box
          sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}
        >
          <Typography typography="s1" fontWeight="fontWeightMedium">
            Revision {revision.revision}
          </Typography>
          <StatusChip status={revision.status} testId="revision-status" />
        </Box>
        <Box sx={{ minWidth: 0 }}>
          <Typography
            typography="s2"
            color="text.secondary"
            noWrap
            title={revision.createdAt}
          >
            Deployed {relativeTime(revision.createdAt)} ·{" "}
            <Box component="span" sx={mono}>
              {shortDigest(revision.bundle.sha256)}
            </Box>{" "}
            · {revision.bundle.files} files
          </Typography>
          <Typography typography="s2" color="text.secondary" noWrap>
            {env.length
              ? `${env.length} ${env.length === 1 ? "variable" : "variables"}`
              : "No variables"}{" "}
            ·{" "}
            {revision.secretRefs.length
              ? `secrets ${revision.secretRefs.join(", ")}`
              : "no secrets"}
          </Typography>
          {revision.message && revision.status === "failed" && (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              {revision.message}
            </Typography>
          )}
        </Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            justifySelf: { xs: "start", md: "end" },
          }}
        >
          {canDiff && (
            <Button
              size="small"
              variant="text"
              color="inherit"
              onClick={() => onToggleDiff(revision.revision)}
              aria-expanded={diffOpen}
              data-testid="revision-diff-toggle"
            >
              {diffOpen ? "Hide diff" : "Diff vs live"}
            </Button>
          )}
          {canRollBackTo(deployment, revision) && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onRollback(revision)}
              startIcon={<DeployIcon name="rollback" size={15} />}
              data-testid="rollback"
            >
              Roll back
            </Button>
          )}
        </Box>
      </Box>
      {diff && <RevisionDiffPanel diff={diff} />}
    </Box>
  );
}

RevisionRow.propTypes = {
  deployment: PropTypes.object.isRequired,
  revision: PropTypes.object.isRequired,
  liveRevisionRecord: PropTypes.object,
  diffOpen: PropTypes.bool.isRequired,
  onToggleDiff: PropTypes.func.isRequired,
  onRollback: PropTypes.func.isRequired,
};

function History({ history }) {
  if (!history.length) return null;
  return (
    <Box>
      <Typography typography="s1" fontWeight="fontWeightMedium" sx={{ mb: 1 }}>
        History
      </Typography>
      <Box
        component="ol"
        data-testid="deployment-history"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {[...history].reverse().map((entry) => (
          <Box
            component="li"
            key={entry.seq}
            data-testid="history-entry"
            data-action={entry.action}
            data-revision={entry.revision}
            sx={{
              display: "flex",
              justifyContent: "space-between",
              gap: 2,
              px: 2,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
              "&:last-of-type": { borderBottom: 0 },
            }}
          >
            <Typography
              typography="s2"
              color="text.primary"
              sx={{ minWidth: 0 }}
            >
              {actionLabel(entry.action)}: revision {entry.revision}
              {entry.previousRevision
                ? ` (from ${entry.previousRevision})`
                : ""}{" "}
              <Box
                component="span"
                sx={{
                  color:
                    entry.outcome === "failed" ? "error.main" : "success.main",
                }}
              >
                {entry.outcome === "failed" ? "failed" : "live"}
              </Box>
            </Typography>
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ flexShrink: 0 }}
              title={entry.at}
            >
              {absoluteTime(entry.at)}
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

History.propTypes = { history: PropTypes.array.isRequired };

export default function RevisionsTab({ deployment }) {
  const [target, setTarget] = useState(null);
  const [expandedDiff, setExpandedDiff] = useState(null);
  const liveRevisionRecord =
    deployment.revisions.find((r) => r.revision === deployment.liveRevision) ||
    null;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 3 }}>
      <Box
        data-testid="revisions-list"
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
        }}
      >
        {deployment.revisions.map((revision) => (
          <RevisionRow
            key={revision.revision}
            deployment={deployment}
            revision={revision}
            liveRevisionRecord={liveRevisionRecord}
            diffOpen={expandedDiff === revision.revision}
            onToggleDiff={(rev) =>
              setExpandedDiff((prev) => (prev === rev ? null : rev))
            }
            onRollback={setTarget}
          />
        ))}
      </Box>
      <History history={deployment.history || []} />
      {target && (
        <RollbackDialog
          deployment={deployment}
          target={target}
          liveRevisionRecord={liveRevisionRecord}
          onClose={() => setTarget(null)}
        />
      )}
    </Box>
  );
}

RevisionsTab.propTypes = { deployment: PropTypes.object.isRequired };
