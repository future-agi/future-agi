import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useSnackbar } from "notistack";
import { useLocation, useNavigate } from "react-router-dom";

import { ClosableDialog } from "src/components/custom-dialog";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import {
  copyThere,
  isCopyThere,
  isMade,
  isSnapshotThere,
  isUnanswered,
  makeErrorText,
  snapshotTaken,
  useMakeOnce,
} from "../api/makeOnce";
import { useDeleteSandbox, useSandboxMutation } from "../api/queries";
import useLinkNotice from "../components/useLinkNotice";
import SandboxIcon from "../components/SandboxIcon";
import {
  agentAtWork,
  chatOfComputer,
  isAgentComputer,
} from "../lib/agentComputer";
import { useFileDrafts } from "../lib/fileDrafts";
import { sandboxPath, sandboxesPath } from "../lib/links";
import {
  PAUSE_HELPER,
  PAUSE_UNAVAILABLE_TEXT,
  hibernatedText,
  isPauseUnavailable,
  pauseErrorText,
  pauseOffOnDeployment,
  pauseOffered,
  resumeErrorText,
  sandboxErrorText,
} from "../lib/offerCopy";
import { mayResume, sandboxState } from "../lib/format";
import { useBillingWay } from "../lib/usePlanPath";

/**
 * Pause, Hibernate / Resume and Delete for a sandbox the caller owns. Pause
 * shows only when the API's `actions.pause` says so (never worked out here).
 * When it says the deployment has pause turned off, the cause and Hibernate
 * show where Pause would be. Run sandboxes get none. Delete leaves for the
 * list before anything re-reads the sandbox. From
 * the confirm on it tells the page it is leaving (`onLeaving(true)`), so the
 * page never redirects on the way out, not even when its own poll reads
 * "destroyed" while the DELETE is in flight; a failed DELETE says so and
 * clears it (`onLeaving(false)`).
 */
export default function DetailActions({ sandbox, onLeaving }) {
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const [confirming, setConfirming] = useState(false);
  const [asking, setAsking] = useState(false);
  const notifyLink = useLinkNotice();
  const billingWay = useBillingWay();
  /** Refused by billing: with the way to put it right, for who may take it. */
  const notifyRefusal = (text, error) => {
    const way = billingWay(error);
    if (!way) return enqueueSnackbar(text, { variant: "error" });
    return notifyLink(text, {
      link: way.label,
      to: way.path,
      variant: "error",
    });
  };
  const notifyError = (error) => notifyRefusal(sandboxErrorText(error), error);
  /** It may have worked all the same: say so, and lead to where it shows. */
  const notifyNotMade = (error, { what, where, link, to }) =>
    isUnanswered(error)
      ? notifyLink(makeErrorText(error, { what, where }), {
          link,
          to,
          variant: isMade(error) ? "info" : "warning",
        })
      : notifyError(error);
  const hibernate = useSandboxMutation((api) => api.hibernate(sandbox.id), {
    onSuccess: () =>
      enqueueSnackbar(hibernatedText(sandbox.name), { variant: "success" }),
    onError: notifyError,
  });
  const api = useSandboxesApi();
  const pause = useSandboxMutation((client) => client.pause(sandbox.id), {
    onError: async (error) => {
      // A 409 names the state in plain words; read it back when EE did not.
      // A pause turned off on the deployment is not a state: no read-back.
      let state;
      if (
        error?.code === "conflict" &&
        !error.detail?.state &&
        !isPauseUnavailable(error)
      ) {
        state = await api
          .get(sandbox.id)
          .then((view) => view.state)
          .catch(() => undefined);
      }
      enqueueSnackbar(pauseErrorText(error, state), { variant: "error" });
    },
  });
  const resume = useSandboxMutation((client) => client.resume(sandbox.id), {
    onError: (error) => notifyRefusal(resumeErrorText(error), error),
  });
  const fork = useMakeOnce(
    (client, input, sent) => client.fork(sandbox.id, input, sent),
    {
      subject: sandbox.id,
      isThere: isCopyThere,
      onMade: (created, { here, again }) => {
        const done = `Forked ${sandbox.name}`;
        if (created?.id && again)
          notifyLink(copyThere(created), {
            link: "Open the copy",
            to: sandboxPath(created.id),
            variant: "info",
          });
        else if (!created?.id || here) {
          enqueueSnackbar(done, { variant: "success" });
          if (created?.id) navigate(sandboxPath(created.id));
        } else
          notifyLink(done, {
            link: "Open the copy",
            to: sandboxPath(created.id),
            variant: "success",
          });
      },
      onFailed: (error) =>
        notifyNotMade(error, {
          what: "The copy",
          where: "the list of sandboxes",
          link: "Open the list",
          to: sandboxesPath(),
        }),
    },
  );
  const snapshotsPath = sandboxPath(sandbox.id, "snapshots");
  const quickSnapshot = useMakeOnce(
    (client, _, sent) => client.snapshot(sandbox.id, sent),
    {
      subject: sandbox.id,
      isThere: (client, snapshot) =>
        isSnapshotThere(client, sandbox.id, snapshot),
      onMade: (snapshot, { again }) =>
        enqueueSnackbar(snapshotTaken(snapshot, again), {
          variant: again ? "info" : "success",
        }),
      onFailed: (error) =>
        notifyNotMade(error, {
          what: "The snapshot",
          where: "the Snapshots tab",
          link: "Open the tab",
          to: snapshotsPath,
        }),
    },
  );
  const { looked } = quickSnapshot;
  const seesSnapshots = useLocation().pathname === snapshotsPath;
  useEffect(() => {
    if (seesSnapshots) looked();
  }, [seesSnapshots, looked]);
  const drafts = useFileDrafts(sandbox.id);
  // The deletion on its way: what takes it back, and whether it has gone out.
  const deletion = useRef(null);
  const destroy = useDeleteSandbox(sandbox.id, {
    onError: (error) => {
      onLeaving?.(false);
      if (deletion.current?.signal.aborted)
        enqueueSnackbar(`${sandbox.name} was not deleted.`, {
          variant: "info",
        });
      else notifyError(error);
    },
    onDeleted: () => {
      // Its files are gone, and so is anything typed over them.
      drafts.clear();
      // Replace: Back must not land on the deleted sandbox's tab.
      navigate(sandboxesPath(), { replace: true });
      enqueueSnackbar(`Deleted ${sandbox.name}`, { variant: "success" });
    },
  });

  const startDeleting = () => {
    const taken = new AbortController();
    const own = {
      signal: taken.signal,
      takeBack: () => taken.abort(),
      isSent: false,
    };
    deletion.current = own;
    onLeaving?.(true);
    destroy.mutate({
      signal: taken.signal,
      onSend: () => {
        own.isSent = true;
      },
    });
  };
  const cancelDeleting = () => {
    setConfirming(false);
    if (!destroy.isPending) return;
    if (deletion.current.isSent)
      enqueueSnackbar(
        `The deletion of ${sandbox.name} is already on its way and can't be taken back.`,
        { variant: "warning" },
      );
    else deletion.current.takeBack();
  };

  if (sandbox.readOnly || sandbox.state === "destroyed") return null;
  const busy =
    hibernate.isPending ||
    pause.isPending ||
    resume.isPending ||
    fork.isPending ||
    quickSnapshot.isPending ||
    destroy.isPending;
  const paused = sandboxState(sandbox) === "paused";
  // The server forks only a running or a hibernated sandbox.
  const canFork =
    ["active", "hibernated"].includes(sandboxState(sandbox)) &&
    typeof api.fork === "function";
  // The server saves no snapshot of an agent's computer while it runs.
  const canSnapshot =
    sandbox.state === "active" &&
    !paused &&
    !isAgentComputer(sandbox) &&
    typeof api.snapshot === "function";

  return (
    <>
      {canSnapshot && (
        <LoadingButton
          size="small"
          variant="outlined"
          color="inherit"
          loading={quickSnapshot.isPending}
          disabled={busy}
          onClick={() => quickSnapshot.press()}
          startIcon={<SandboxIcon name="camera" size={14} />}
          data-testid="sandbox-quick-snapshot"
        >
          Snapshot
        </LoadingButton>
      )}
      {canFork && (
        <LoadingButton
          size="small"
          variant="outlined"
          color="inherit"
          loading={fork.isPending}
          disabled={busy}
          onClick={() =>
            fork.press({ name: `${sandbox.name}-fork`.slice(0, 120) })
          }
          startIcon={<SandboxIcon name="fork" size={14} />}
          data-testid="sandbox-fork"
        >
          Fork
        </LoadingButton>
      )}
      {sandbox.state === "active" && (
        <LoadingButton
          size="small"
          variant="outlined"
          color="inherit"
          loading={hibernate.isPending}
          disabled={busy}
          onClick={() =>
            isAgentComputer(sandbox) ? setAsking(true) : hibernate.mutate()
          }
          startIcon={<SandboxIcon name="stop" size={14} />}
          data-testid="sandbox-hibernate"
        >
          Hibernate
        </LoadingButton>
      )}
      {sandbox.state === "active" &&
        !paused &&
        pauseOffOnDeployment(sandbox) && (
          <Typography
            typography="s2"
            color="text.secondary"
            // On a narrow window a row of its own, below the buttons.
            sx={{
              order: { xs: 1, md: 0 },
              flexBasis: { xs: "100%", md: "auto" },
              maxWidth: { md: 320 },
            }}
            data-testid="sandbox-pause-unavailable"
          >
            {PAUSE_UNAVAILABLE_TEXT}
          </Typography>
        )}
      {pauseOffered(sandbox) && !paused && (
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            alignItems: "flex-start",
            gap: 0.5,
            maxWidth: 320,
          }}
        >
          <LoadingButton
            size="small"
            variant="outlined"
            color="inherit"
            loading={pause.isPending}
            disabled={busy}
            onClick={() => pause.mutate()}
            startIcon={<SandboxIcon name="pause" size={14} />}
            aria-describedby="sandbox-pause-help"
            data-testid="sandbox-pause"
          >
            Pause
          </LoadingButton>
          <Typography
            id="sandbox-pause-help"
            typography="s2"
            color="text.secondary"
          >
            {PAUSE_HELPER}
          </Typography>
        </Box>
      )}
      {/* The page's one Resume, in Hibernate's style: the Run and Files tabs
          point here instead of offering their own. */}
      {mayResume(sandbox) && (
        <LoadingButton
          size="small"
          variant="outlined"
          color="inherit"
          loading={resume.isPending}
          disabled={busy}
          onClick={() => resume.mutate()}
          startIcon={<SandboxIcon name="play" size={14} />}
          data-testid="sandbox-resume"
        >
          Resume
        </LoadingButton>
      )}
      <Button
        size="small"
        color="inherit"
        disabled={busy}
        onClick={() => setConfirming(true)}
        startIcon={<SandboxIcon name="trash" size={14} />}
        data-testid="sandbox-delete"
        sx={{ color: "text.secondary" }}
      >
        Delete
      </Button>
      <ConfirmDialog
        open={asking}
        title="Hibernate the computer of an agent?"
        // The server lets nobody else hibernate it, also no owner or admin.
        body={`${agentAtWork(sandbox)} Its files are kept, and it wakes when the agent needs it again.${
          chatOfComputer(sandbox)
            ? ""
            : " Only the person whose agent it is can hibernate it."
        }`}
        confirmLabel="Hibernate"
        onClose={() => setAsking(false)}
        onConfirm={() => {
          setAsking(false);
          hibernate.mutate();
        }}
      />
      <ClosableDialog
        open={confirming}
        onClose={cancelDeleting}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle sx={{ typography: "m3" }}>
          Delete {sandbox.name}?
        </DialogTitle>
        <DialogContent>
          {isAgentComputer(sandbox) && (
            <Typography
              typography="s1"
              color="text.primary"
              sx={{ mb: 1 }}
              data-testid="sandbox-delete-agent"
            >
              {agentAtWork(sandbox)}
            </Typography>
          )}
          <Typography typography="s1" color="text.secondary">
            Its container stops and its files are removed. Restore a snapshot as
            a new sandbox first if you need its files later.
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button color="inherit" onClick={cancelDeleting}>
            Cancel
          </Button>
          <LoadingButton
            color="error"
            variant="contained"
            loading={destroy.isPending}
            onClick={startDeleting}
            data-testid="sandbox-delete-confirm"
          >
            Delete
          </LoadingButton>
        </DialogActions>
      </ClosableDialog>
    </>
  );
}

DetailActions.propTypes = {
  sandbox: PropTypes.object.isRequired,
  onLeaving: PropTypes.func,
};
