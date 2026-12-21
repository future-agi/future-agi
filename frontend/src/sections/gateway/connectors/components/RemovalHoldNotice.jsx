import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import {
  REMOVAL_ACCESS_UNKNOWN,
  REMOVAL_READ_LIMIT,
  REMOVAL_SUPPORT,
} from "../removal-hold";
import { RETRY_DISCONNECT } from "./connection-cleanup";

export default function RemovalHoldNotice({
  hold,
  appName,
  absent = false,
  settled = false,
  checking = false,
  noConnectionShown = false,
  cleanupWarning,
  vendorWarning,
  onRetryOwn,
  onCheckOwn,
  retryingOwn,
  onCheck,
  onSetUpAgain,
  onConnectAgain,
  freshNote,
  onClose,
}) {
  const { phase, localOutcome, actionClass, gatewaySynced, removalVersion } =
    hold;
  const pending = phase === "delete_sent";
  const removed = localOutcome === "removed";
  const refused = localOutcome === "refused";
  const pushConfirmed =
    removed && gatewaySynced === true && Number.isFinite(removalVersion);
  const warning =
    (!pending && !pushConfirmed) || Boolean(cleanupWarning || vendorWarning);
  const noticeRef = useRef(null);
  useEffect(() => {
    // Wait until the closing review releases its focus trap. The same alert
    // is reused for subsequent inventory reads; these do not steal focus.
    const id = window.requestAnimationFrame(() => noticeRef.current?.focus());
    return () => window.cancelAnimationFrame(id);
  }, [hold.operationId, phase]);
  const outcome = pending
    ? actionClass === "setup_only"
      ? "Removing setup…"
      : "Disconnecting…"
    : removed && appName
      ? `The organization's saved setup for ${appName} was removed.`
      : refused
        ? "The setup could not be removed."
        : absent
          ? "This setup is no longer listed. We couldn't confirm the removal or gateway update."
          : !removed
            ? "We sent the removal but didn't get a reply. We don't know whether the setup was removed or whether agents still have access."
            : null;
  const unverifiedPush = !pending && !pushConfirmed;
  return (
    <Alert
      ref={noticeRef}
      tabIndex={-1}
      data-testid="drawer-notice"
      aria-busy={pending || undefined}
      severity={warning ? "warning" : settled ? "success" : "info"}
      role={warning ? "alert" : "status"}
      sx={{
        alignItems: "flex-start",
        "& .MuiAlert-icon": { flexShrink: 0 },
        "& .MuiAlert-message": { minWidth: 0, overflowWrap: "anywhere" },
      }}
    >
      <Stack spacing={1}>
        {outcome && <Typography>{outcome}</Typography>}
        {pushConfirmed && (
          <Typography>
            The gateway confirmed the configuration update.
          </Typography>
        )}
        {cleanupWarning && <Typography>{cleanupWarning}</Typography>}
        {vendorWarning && <Typography>{vendorWarning}</Typography>}
        {unverifiedPush && <Typography>{REMOVAL_ACCESS_UNKNOWN}</Typography>}
        {noConnectionShown && (
          <Typography data-testid="drawer-disconnect-state">
            No connection shown
          </Typography>
        )}
        {checking && !pending && <Typography>Checking setup…</Typography>}
        {!pending && !settled && (
          <>
            {onCheck && <Typography>{REMOVAL_READ_LIMIT}</Typography>}
            {unverifiedPush && <Typography>{REMOVAL_SUPPORT}</Typography>}
            <Stack
              direction={{ xs: "column", sm: "row" }}
              flexWrap="wrap"
              gap={1}
            >
              {onRetryOwn && (
                <Button
                  variant="outlined"
                  onClick={onRetryOwn}
                  disabled={retryingOwn || checking}
                >
                  {RETRY_DISCONNECT}
                </Button>
              )}
              {onCheckOwn && (
                <Button
                  variant="outlined"
                  onClick={onCheckOwn}
                  disabled={checking}
                >
                  Check again
                </Button>
              )}
              {onCheck && (
                <Button
                  variant="outlined"
                  onClick={onCheck}
                  disabled={checking}
                >
                  Check removal status
                </Button>
              )}
              {onSetUpAgain && (
                <Button
                  variant="outlined"
                  onClick={onSetUpAgain}
                  disabled={checking}
                >
                  Set up again
                </Button>
              )}
              <Button variant="outlined" onClick={onClose}>
                Back to Connectors
              </Button>
            </Stack>
          </>
        )}
        {settled &&
          (onConnectAgain ? (
            <Stack spacing={1} alignItems="flex-start">
              <Button
                variant="contained"
                color="primary"
                onClick={onConnectAgain}
              >
                Connect again
              </Button>
              <Typography>{freshNote}</Typography>
            </Stack>
          ) : (
            <Button variant="outlined" onClick={onClose}>
              Back to Connectors
            </Button>
          ))}
      </Stack>
    </Alert>
  );
}

RemovalHoldNotice.propTypes = {
  hold: PropTypes.object.isRequired,
  appName: PropTypes.string,
  absent: PropTypes.bool,
  settled: PropTypes.bool,
  checking: PropTypes.bool,
  noConnectionShown: PropTypes.bool,
  cleanupWarning: PropTypes.string,
  vendorWarning: PropTypes.string,
  onRetryOwn: PropTypes.func,
  onCheckOwn: PropTypes.func,
  retryingOwn: PropTypes.bool,
  onCheck: PropTypes.func,
  onSetUpAgain: PropTypes.func,
  onConnectAgain: PropTypes.func,
  freshNote: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};
