import React, { useCallback, useId, useRef, useState } from "react";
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

import {
  deploymentKeys,
  newIdempotencyKey,
  retryIdempotent,
  useDeploymentMutation,
} from "../../api/queries";
import { startWaitOf } from "../../lib/holdState";
import { computeRevisionDiff } from "../../lib/revisionDiff";
import ActionError from "./ActionError";
import KeepTrafficChoice from "./KeepTrafficChoice";
import ReasonField from "./ReasonField";
import RevisionDiffPanel from "./RevisionDiffPanel";
import { OVERTAKEN, switchNews } from "./actionCopy";
import { useSwitchover } from "./useSwitchover";
import { useUnansweredSwitch } from "./useUnansweredSwitch";

export default function RollbackDialog({
  deployment,
  target,
  liveRevisionRecord,
  onClose,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";
  const [reason, setReason] = useState("");
  const bodyId = useId();
  // What was live when the question was drawn, as the words above it say.
  const [resolvedLive] = useState(
    () =>
      liveRevisionRecord ??
      (deployment.revisions || []).find(
        (r) => r.revision === deployment.liveRevision,
      ) ??
      null,
  );
  const diff = computeRevisionDiff(resolvedLive, target);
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
      // With a second copy the server answers once that copy runs, and until
      // then it refuses the same request again: a lost answer is not re-sent.
      retry: (count, error) =>
        !sent.current.keepTraffic && retryIdempotent(count, error),
      onSuccess: () => {
        enqueueSnackbar(`Rolling back to revision ${target.revision}`, {
          variant: "info",
        });
        onClose();
      },
    },
  );
  const switchover = useSwitchover(
    deployment,
    target.revision,
    rollback.isPending,
  );
  const question = useUnansweredSwitch(deployment, {
    action: "rollback",
    revision: target.revision,
    expected: expected.current,
    isPending: rollback.isPending,
    error: rollback.error,
    onDone: () => {
      enqueueSnackbar(`Revision ${target.revision} is live already`, {
        variant: "info",
      });
      onClose();
    },
    onStarted: (operation) => {
      const [text, variant] = switchNews(operation, {
        going: `Rolling back to revision ${target.revision}`,
        done: `Rolled back to revision ${target.revision}`,
      });
      enqueueSnackbar(text, { variant });
      onClose();
    },
  });
  const error = question.isOver ? null : rollback.error;
  const nowIs = startWaitOf(deployment) ? "down now" : "live now";
  const live = question.isStale ? "no longer live" : nowIs;
  const submit = () => {
    question.noteSent();
    const text = reason.trim();
    key.current = newIdempotencyKey("rollback");
    sent.current = {
      expectedRevision: expected.current,
      ...(text ? { reason: text } : {}),
      ...switchover.body,
    };
    rollback.mutate();
  };
  return (
    <ClosableDialog
      open
      onClose={rollback.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      aria-describedby={bodyId}
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        Roll back to revision {target.revision}?
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography id={bodyId} typography="s1" color="text.secondary">
          Revision {expected.current} is{" "}
          {live}. Revision {target.revision} starts again with the bundle and
          settings it was deployed with.{" "}
          <span data-testid="switchover-note">{switchover.sentence}</span> If
          anything changed since you opened this, nothing happens.
        </Typography>
        {switchover.offered && (
          <KeepTrafficChoice
            checked={switchover.keep}
            disabled={rollback.isPending}
            onChange={(next) => {
              // Like an edited reason: a new decision.
              if (rollback.error) rollback.reset();
              switchover.setWanted(next);
            }}
          />
        )}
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
        {(error || question.isOvertaken) && (
          <ActionError
            error={question.isOvertaken ? OVERTAKEN : error}
            kind="rollback"
            withSecondCopy={Boolean(sent.current.keepTraffic)}
            canSwitchOff={switchover.offered}
            // It can also have been sent twice within this press.
            resent={question.isUnanswered || rollback.failureCount > 1}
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
          disabled={rollback.isPending || question.isStale}
          data-testid="confirm-rollback"
        >
          {rollback.isPending
            ? switchover.keep
              ? "Starting a second copy…"
              : "Rolling back…"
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
