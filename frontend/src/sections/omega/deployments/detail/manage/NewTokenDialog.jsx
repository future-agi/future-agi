import React, { useId, useRef, useState } from "react";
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
import { replayBlockProps } from "src/utils/replay-block";

import {
  newIdempotencyKey,
  retryIdempotent,
  useDeployment,
  useDeploymentMutation,
} from "../../api/queries";
import AccessTokenNotice from "../../components/AccessTokenNotice";
import {
  doubtAccessToken,
  forgetAccessToken,
  hideSavedAccessToken,
} from "../../lib/accessTokens";
import { absoluteTime, isBusy } from "../../lib/format";
import { isHostOnly } from "../../lib/reach";
import ActionError from "../actions/ActionError";
import { useRefreshDeployments } from "../actions/useDeploymentAction";

const A_DAY = 24 * 60 * 60;

/** No answer, or none that says so: the token may be made or not. */
const isUncertain = (error) =>
  !(error?.status >= 400 && error.status < 500) &&
  error?.code !== "deployments_unavailable";

const isAhead = (iso) => Date.parse(iso) > Date.now();

/**
 * Make a new access token, say what happens to the ones in use, and show the
 * new one here, once.
 *
 * A deployment knows its current token and, at a public address, one from
 * before for as long as that one was given. So the current token can be kept
 * for a day only while no earlier one still runs: with a second new token,
 * programs on the earlier one are cut off. The same after a reply that got
 * lost, where the token in use already is the earlier one. The dialog says so
 * then, and keeps nothing.
 */
export default function NewTokenDialog({ deployment, onClose }) {
  const { id, name } = deployment;
  // A row of the list does not say whether an earlier token still works, and
  // somebody else may have made one: read it before saying what will happen.
  const detail = useDeployment(id, { refetchOnMount: "always" });
  const now = detail.data ?? deployment;
  const refresh = useRefreshDeployments();
  const [openedAt] = useState(() => Date.now());
  const read = detail.dataUpdatedAt >= openedAt;
  const [keepOld, setKeepOld] = useState(true);
  const [result, setResult] = useState(null);
  // One press: its key and what it asks for, the same for every repeat of it.
  const press = useRef(null);
  const sending = useRef(false);
  const minted = useRef(false);
  const bodyId = useId();

  const rotate = useDeploymentMutation(
    async (api, { keep, key }) => {
      const answer = await api.rotateToken(id, {
        overlapSeconds: keep ? A_DAY : 0,
        idempotencyKey: key,
      });
      minted.current = Boolean(answer?.accessToken);
      return answer;
    },
    {
      retry: (count, error) => {
        // The token may be made although the repeat is refused.
        if (isUncertain(error)) press.current.uncertain = true;
        return retryIdempotent(count, error);
      },
      onSuccess: () => {
        // The token is in one reply only. When that reply got lost, a repeat
        // answers without it, and the token held here is the replaced one.
        if (!minted.current) forgetAccessToken(id);
        setResult(minted.current ? "shown" : "lost");
      },
      onError: () => {
        if (press.current.uncertain) doubtAccessToken(id);
      },
      onSettled: () => {
        sending.current = false;
      },
    },
  );

  const live = Number.isSafeInteger(now.liveRevision);
  const earlier =
    !isHostOnly(now) && isAhead(now.previousTokenExpiresAt)
      ? now.previousTokenExpiresAt
      : null;
  // After a lost reply the token in use is the earlier one.
  const lost = result === "lost";
  const cutsOff = Boolean(earlier) || (lost && press.current.keep);
  const canKeep = live && !isHostOnly(now) && read && !cutsOff && !lost;
  // While a press runs and until it is settled, the page says what that press
  // asked for; the deployment changes underneath it.
  const uncertain = Boolean(rotate.error && press.current?.uncertain);
  const settled = !rotate.isPending && !uncertain;
  const plan = settled
    ? { live, earlier, cutsOff, canKeep, keep: canKeep && keepOld, lost }
    : press.current;

  const send = () => {
    // A double click is one press.
    if (sending.current) return;
    sending.current = true;
    rotate.mutate(press.current);
  };
  const submit = () => {
    if (sending.current) return;
    press.current = { ...plan, key: newIdempotencyKey("token") };
    send();
  };

  const close = () => {
    if (result === "shown") hideSavedAccessToken(id);
    onClose();
  };

  const busy = settled && isBusy(now.status);
  let old = `The current token stops working at once, so every program that calls ${name} needs the new one.`;
  if (plan.keep)
    old =
      "The current token keeps working for 24 hours, so you can change your programs one by one.";
  // The token nobody saw stops; what programs use is told in the warning, or
  // has stopped already.
  if (plan.lost)
    old = plan.cutsOff
      ? ""
      : `The token from before no longer works, so every program that calls ${name} needs the new one.`;
  // Two tokens stop, so the text tells the older one from the current one.
  const before = plan.lost
    ? "The access token from before, which your programs use now, stops at once."
    : "The access token from before, which the current one replaced, stops at once too.";
  const consequence = plan.live
    ? `${name} restarts with the new token and answers no calls for a short time. ${old}`
    : `Nothing is running yet: ${name} starts with the new token.`;

  return (
    <ClosableDialog
      open
      onClose={rotate.isPending ? undefined : close}
      maxWidth="xs"
      fullWidth
      aria-describedby={result === "shown" ? undefined : bodyId}
      PaperProps={replayBlockProps()}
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
            {plan.lost && (
              <Alert
                severity="warning"
                variant="outlined"
                data-testid="token-lost"
              >
                {name} has a new token, but it did not reach this page, so
                nobody can use it. Make another one.
              </Alert>
            )}
            <Typography id={bodyId} typography="s1" color="text.secondary">
              {consequence}
            </Typography>
            {plan.cutsOff && (
              <Alert
                severity="warning"
                variant="outlined"
                data-testid="token-from-before"
              >
                {before}
                {plan.earlier &&
                  ` If you do not make another token now, that one works until ${absoluteTime(plan.earlier)}.`}
              </Alert>
            )}
            {plan.canKeep && (
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={plan.keep}
                    disabled={!settled}
                    onChange={(event) => setKeepOld(event.target.checked)}
                    inputProps={{ "data-testid": "keep-old-token" }}
                  />
                }
                label="Keep the current token for 24 hours"
              />
            )}
            {uncertain && (
              <Alert
                severity="error"
                variant="outlined"
                data-testid="action-error"
              >
                {rotate.error.message} {name} may have a new token all the same,
                and then the current one is replaced. Try again to find out:
                that never makes a second one.
              </Alert>
            )}
            {rotate.error && !uncertain && (
              <ActionError
                error={rotate.error}
                kind="token"
                onRetry={send}
                onRefresh={async () => {
                  await refresh();
                  onClose();
                }}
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
            {busy && (
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ mr: "auto" }}
              >
                Wait for the current change to finish.
              </Typography>
            )}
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
              color={plan.keep || !plan.live ? "primary" : "error"}
              onClick={uncertain ? send : submit}
              disabled={
                rotate.isPending ||
                busy ||
                !(read || detail.isFetchedAfterMount)
              }
              data-testid="confirm-token"
            >
              {rotate.isPending && "Making it…"}
              {!rotate.isPending &&
                (uncertain ? "Try again" : "Make a new token")}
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
