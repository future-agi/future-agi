import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControlLabel from "@mui/material/FormControlLabel";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";

import {
  newIdempotencyKey,
  retryIdempotent,
  useDeploymentMutation,
} from "../../api/queries";
import AccessTokenNotice from "../../components/AccessTokenNotice";
import {
  forgetAccessToken,
  hideSavedAccessToken,
} from "../../lib/accessTokens";
import { isHostOnly } from "../../lib/reach";
import ActionError from "../actions/ActionError";

const A_DAY = 24 * 60 * 60;

/**
 * Make a new access token, say what happens to the one in use, and show the
 * new one here, once. At a public address the old token can keep working for a
 * day; an agent that only its own machine reaches knows one token at a time.
 */
export default function NewTokenDialog({ deployment, onClose }) {
  const { id, name } = deployment;
  const live = Number.isSafeInteger(deployment.liveRevision);
  const canKeepOld = live && !isHostOnly(deployment);
  const [keepOld, setKeepOld] = useState(canKeepOld);
  const [result, setResult] = useState(null);
  const key = useRef(null);
  const minted = useRef(false);

  const rotate = useDeploymentMutation(
    async (api) => {
      const detail = await api.rotateToken(id, {
        overlapSeconds: keepOld ? A_DAY : 0,
        idempotencyKey: key.current,
      });
      minted.current = Boolean(detail?.accessToken);
      return detail;
    },
    {
      retry: retryIdempotent,
      onSuccess: () => {
        // The token is in one reply only. When that reply got lost, a repeat
        // answers without it, and the token held here is the replaced one.
        if (!minted.current) forgetAccessToken(id);
        setResult(minted.current ? "shown" : "lost");
      },
    },
  );
  const submit = () => {
    key.current = newIdempotencyKey("token");
    setResult(null);
    rotate.mutate();
  };

  const close = () => {
    if (result === "shown") hideSavedAccessToken(id);
    onClose();
  };

  const oldToken = keepOld
    ? "The current token keeps working for 24 hours, so you can change your programs one by one."
    : `The current token stops working at once, so every program that calls ${name} needs the new one.`;

  return (
    <ClosableDialog
      open
      onClose={rotate.isPending ? undefined : close}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        {result === "shown"
          ? `New access token for ${name}`
          : "Make a new access token?"}
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        {result === "shown" ? (
          <>
            <AccessTokenNotice id={id} canHide={false} />
            <Typography typography="s2" color="text.secondary">
              {live
                ? `${name} is restarting. The new token works when it is live again.`
                : `The new token works once ${name} is live.`}
            </Typography>
          </>
        ) : (
          <>
            <Typography typography="s1" color="text.secondary">
              {live
                ? `${name} restarts with the new token and answers no calls for a short time. ${oldToken}`
                : `Nothing is running yet: ${name} starts with the new token.`}
            </Typography>
            {canKeepOld && (
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={keepOld}
                    onChange={(event) => setKeepOld(event.target.checked)}
                    inputProps={{ "data-testid": "keep-old-token" }}
                  />
                }
                label="Keep the current token for 24 hours"
              />
            )}
            {result === "lost" && (
              <Alert
                severity="warning"
                variant="outlined"
                data-testid="token-lost"
              >
                {name} has a new token, but it did not reach this page. Make
                another one.
              </Alert>
            )}
            {rotate.error && (
              <ActionError
                error={rotate.error}
                kind="token"
                onRetry={() => rotate.mutate()}
              />
            )}
          </>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        {result === "shown" ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={close}
            data-testid="token-done"
          >
            Done
          </Button>
        ) : (
          <>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={onClose}
              disabled={rotate.isPending}
            >
              Cancel
            </Button>
            <Button
              size="small"
              variant="contained"
              color={keepOld || !live ? "primary" : "error"}
              onClick={submit}
              disabled={rotate.isPending}
              data-testid="confirm-token"
            >
              {rotate.isPending ? "Making it…" : "Make a new token"}
            </Button>
          </>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

NewTokenDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
