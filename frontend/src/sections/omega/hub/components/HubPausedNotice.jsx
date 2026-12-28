import React from "react";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Typography from "@mui/material/Typography";

import { useHubMe } from "../api/queries";

// Above every Hub page while the Hub is paused. The server then still answers
// every read, and every write that stops or takes down work; it refuses the
// others, and downloads too when the pause covers them (omega_rollout/
// hub_gate.py). So this names what waits and what still works.
export default function HubPausedNotice() {
  const { data: me } = useHubMe();
  return (
    <Alert
      severity="warning"
      role="status"
      data-testid="hub-paused-notice"
      sx={{ "& .MuiAlert-message": { minWidth: 0, overflowWrap: "anywhere" } }}
    >
      <AlertTitle sx={{ typography: "s1", fontWeight: 600 }}>
        Hub is paused
      </AlertTitle>
      <Typography typography="s2" component="div">
        You can look at everything. Uploads, checks, reviews and likes wait
        until the Hub is back, and downloads may be refused until then. You can
        still withdraw a submission, yank a version, unlist an entry and revoke
        a token.
      </Typography>
      {me?.isMaintainer && (
        <Typography typography="s2" component="div" sx={{ mt: 0.5 }}>
          As a maintainer you can still remove, unrank or yank an entry from its
          own page, suspend a publisher and block files.
        </Typography>
      )}
    </Alert>
  );
}
