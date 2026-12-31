import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { v4 as uuidv4 } from "uuid";

import { ConfirmDialog } from "src/components/custom-dialog";
import { extractQuotaWindows, formatAbsoluteReset } from "../utils/resetWindow";
import {
  extractPoolError,
  useConsumeLimitReset,
  useLimitReset,
} from "./hooks/useAccountPools";
import {
  clearResetAttempt,
  isFinalOutcome,
  limitResetFacts,
  readResetAttempt,
  resetOutcome,
  resetsText,
  saveResetAttempt,
  windowResetText,
} from "./limitReset";

const UNCONFIRMED = resetOutcome({ outcome: "unconfirmed" });

// Codes of a 503 that say the provider was not asked.
const NOT_SENT = new Set(["gateway_unavailable", "reset_not_started"]);
// Refusals of one request, which say nothing about an earlier one.
const REFUSALS = new Set(["refused", "reauth_required"]);

// The error of a request that may still have reached the provider.
const mayHaveBeenSent = (err) => {
  const status = err?.statusCode ?? err?.response?.status;
  if (status == null) return true;
  return status >= 500 && !(status === 503 && NOT_SENT.has(err?.error?.code));
};

function ResetFacts({ account, limitReset }) {
  const windows = extractQuotaWindows(account.quota);
  const fullest = Math.max(0, ...windows.map((item) => item.usedPct));
  const expires = formatAbsoluteReset(limitReset?.next_expires_at);
  const isShared =
    account.scope === "workspace_pool" || account.scope === "workspace";
  const owner = account.owner_name || account.owner_email;
  return (
    <Stack spacing={1}>
      <Typography typography="s1">
        {`This uses 1 of ${resetsText(limitReset.available_count)}. It cannot be undone.`}
      </Typography>
      {windows.map((item) => (
        <Typography key={item.id} typography="s2" color="text.secondary">
          {windowResetText(item)}
        </Typography>
      ))}
      {expires && (
        <Typography typography="s2" color="text.secondary">
          {`This reset expires on ${expires}.`}
        </Typography>
      )}
      {windows.length > 0 && fullest < 50 && (
        <Alert severity="warning">
          You still have more than half of this limit left.
        </Alert>
      )}
      {isShared && (
        <Typography typography="s2" color="text.secondary">
          {`This account is shared with your organization${owner ? ` and connected by ${owner}` : ""}.`}
        </Typography>
      )}
    </Stack>
  );
}

ResetFacts.propTypes = {
  account: PropTypes.object.isRequired,
  limitReset: PropTypes.object.isRequired,
};

/** Asks before one of the account's limit resets is spent, and says how it
 * went. Mounted only while it is open. */
export default function ResetLimitDialog({ account, onClose }) {
  const accountId = account.id;
  const statusQuery = useLimitReset(accountId);
  const consume = useConsumeLimitReset();
  // An attempt that was sent before, for example ahead of a reload, is
  // finished first: what became of it is not known.
  const [attempt, setAttempt] = useState(
    () => readResetAttempt(accountId) || { id: uuidv4(), sent: false },
  );
  const [result, setResult] = useState(attempt.sent ? UNCONFIRMED : null);
  const [canCheckAgain, setCanCheckAgain] = useState(attempt.sent);
  const inFlight = useRef(false);

  useEffect(() => {
    // Only a new attempt: one that finished meanwhile must not come back.
    if (!attempt.sent && !result) saveResetAttempt(accountId, attempt);
  }, [accountId, attempt, result]);

  const saved = account.quota?.limit_reset;
  const limitReset = statusQuery.data?.state ? statusQuery.data : saved;
  const facts = limitResetFacts(limitReset);
  const ready = facts?.button === "on";
  const isPending = consume.isPending;

  const finish = (outcome) => {
    clearResetAttempt(accountId);
    setCanCheckAgain(false);
    setResult(outcome);
  };
  const keepOpen = (id, outcome) => {
    const next = { id, sent: true };
    saveResetAttempt(accountId, next);
    setAttempt(next);
    setCanCheckAgain(true);
    setResult(outcome);
  };

  const send = async () => {
    if (inFlight.current) return;
    // An attempt whose earlier result is open stays open until it is known.
    const wasOpen = attempt.sent;
    const sent = { id: attempt.id, sent: true };
    if (!saveResetAttempt(accountId, sent)) {
      setResult({
        severity: "error",
        message:
          "This browser does not let the page keep the attempt, so a reload could use a second reset. Nothing was sent.",
      });
      return;
    }
    inFlight.current = true;
    try {
      const res = await consume.mutateAsync({
        accountId,
        redeemRequestId: attempt.id,
      });
      if (wasOpen && REFUSALS.has(res?.outcome)) {
        keepOpen(attempt.id, resetOutcome(res, { wasOpen }));
      } else if (isFinalOutcome(res?.outcome)) finish(resetOutcome(res));
      // The server names another attempt when an earlier one is still open.
      else keepOpen(res?.redeem_request_id || attempt.id, UNCONFIRMED);
    } catch (err) {
      const isBusy = err?.outcome === "reset_in_progress";
      if (isBusy || !mayHaveBeenSent(err)) {
        const outcome = isBusy
          ? resetOutcome(err)
          : {
              severity: "error",
              message: `${extractPoolError(err, "The reset was refused.")}${wasOpen ? "" : " No reset was used."}`,
            };
        // Refused before it began: a later try is a new attempt.
        if (wasOpen) keepOpen(attempt.id, outcome);
        else finish(outcome);
      } else {
        keepOpen(attempt.id, UNCONFIRMED);
      }
    } finally {
      inFlight.current = false;
    }
  };

  const close = () => {
    if (isPending) return;
    if (!attempt.sent && !result) clearResetAttempt(accountId);
    onClose();
  };

  let content;
  if (result) {
    content = (
      <Alert severity={result.severity} data-testid="reset-limit-result">
        {result.message}
      </Alert>
    );
  } else if (ready) {
    content = <ResetFacts account={account} limitReset={limitReset} />;
  } else {
    content = (
      <Typography typography="s1">
        {[facts?.text || "Resets not checked", facts?.reason]
          .filter(Boolean)
          .join(". ")}
      </Typography>
    );
  }

  let action = null;
  if (canCheckAgain || (!result && ready)) {
    action = (
      <Button
        size="small"
        variant="contained"
        color="primary"
        disabled={isPending}
        onClick={send}
        data-testid="confirm-reset-limit-btn"
      >
        {(isPending && (canCheckAgain ? "Checking…" : "Resetting…")) ||
          (canCheckAgain ? "Check again" : "Use 1 reset")}
      </Button>
    );
  }

  return (
    <ConfirmDialog
      open
      onClose={close}
      closeDisabled={isPending}
      focusCancel
      cancelLabel={!result && ready ? "Keep it" : "Close"}
      title={`Use a limit reset for "${account.label || account.provider}"?`}
      content={content}
      action={action}
      data-testid="reset-limit-dialog"
    />
  );
}

ResetLimitDialog.propTypes = {
  account: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
