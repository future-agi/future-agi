import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import Section from "src/components/section";
import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import { STOPPED_LABEL, isBusy } from "../../lib/format";
import { actionStatusLabel, isStopped, stoppedLine } from "./actionCopy";
import RedeployDialog from "./RedeployDialog";
import RestartDialog from "./RestartDialog";
import ResumeDialog from "./ResumeDialog";
import StopDialog from "./StopDialog";

const DIALOGS = {
  stop: StopDialog,
  resume: ResumeDialog,
  restart: RestartDialog,
  redeploy: RedeployDialog,
};

/** A button and, when it is disabled, the sentence saying why (its description). */
function Slot({ children, reason, reasonId }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
      {children(reason ? reasonId : undefined)}
      {reason && (
        <Typography
          id={reasonId}
          typography="s2"
          color="text.secondary"
          data-testid={reasonId}
        >
          {reason}
        </Typography>
      )}
    </Box>
  );
}

Slot.propTypes = {
  children: PropTypes.func.isRequired,
  reason: PropTypes.string,
  reasonId: PropTypes.string,
};

export default function ActionsCard({ deployment }) {
  const [open, setOpen] = useState(null);
  const canManage = useCanManageDeployments();
  const stopped = isStopped(deployment);
  const busy = isBusy(deployment.status);
  const live = deployment.liveRevision;
  const N = live;
  const Dialog = open ? DIALOGS[open] : null;

  const button = (kind, label, disabled, describedBy) => (
    <Button
      aria-describedby={describedBy}
      size="small"
      variant="outlined"
      color="inherit"
      disabled={!canManage || disabled}
      onClick={() => setOpen(kind)}
      data-testid={`action-${kind}`}
    >
      {label}
    </Button>
  );

  let stopReason = "";
  if (stopped) stopReason = "Already stopped.";
  else if (busy) stopReason = "Wait for the current operation to finish.";
  else if (!live) stopReason = "Nothing is serving.";

  return (
    <Section variant="panel" title="Actions" data-testid="actions-card">
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.25,
          minWidth: 0,
        }}
      >
        <Box sx={{ display: "flex", justifyContent: "space-between", gap: 2 }}>
          <Typography typography="s2" color="text.secondary">
            Status
          </Typography>
          <Typography typography="s2" data-testid="actions-status">
            {stopped ? STOPPED_LABEL : actionStatusLabel(deployment.status)}
          </Typography>
        </Box>
        {stopped && deployment.stopped && (
          <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
            <Typography typography="s2" data-testid="stopped-by">
              {stoppedLine(deployment.stopped)}
            </Typography>
            {deployment.stopped.reason && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="stopped-reason"
              >
                {`Reason: ${deployment.stopped.reason}`}
              </Typography>
            )}
          </Box>
        )}
        {!canManage && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="actions-role-note"
          >
            Only workspace admins can stop, resume, restart or redeploy.
          </Typography>
        )}
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
          <Slot reason={stopReason} reasonId="stop-disabled-reason">
            {(describedBy) =>
              button(
                "stop",
                "Stop deployment",
                Boolean(stopReason),
                describedBy,
              )
            }
          </Slot>
          {stopped && button("resume", "Resume deployment", false)}
          {deployment.status === "live" &&
            live &&
            !stopped &&
            button("restart", `Restart revision ${N}`, false)}
          {live && !stopped && (
            <Slot
              reason={busy ? "Wait for the current operation to finish." : ""}
              reasonId="redeploy-busy-reason"
            >
              {(describedBy) =>
                button("redeploy", `Redeploy revision ${N}`, busy, describedBy)
              }
            </Slot>
          )}
        </Box>
        {Dialog && (
          <Dialog deployment={deployment} onClose={() => setOpen(null)} />
        )}
      </Box>
    </Section>
  );
}

ActionsCard.propTypes = { deployment: PropTypes.object.isRequired };
