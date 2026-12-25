/* eslint-disable react-refresh/only-export-components */
import React, { useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";
import { copyText } from "src/sections/omega/code/clipboard";
import { replayBlockProps } from "src/utils/replay-block";

const COPY_FAILED = "Couldn't copy. Select the text and copy it by hand.";

export const MONO_FONT =
  '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

export function errorText(err, fallback = "The change could not be saved.") {
  if (!err) return "";
  if (typeof err === "string") return err;
  return err.message || fallback;
}

/** Codes of the sign-in step and of the gateway: about the way to EE. */
const ON_THE_WAY = /^(?:(?:invalid_)?(?:session|omega)|verification)_/;

/**
 * Whether EE itself says that it does not have this. A connection that breaks,
 * or a server that is busy or restarting (a 503 without such a code), says
 * nothing about it.
 */
export function isFeatureUnavailable(err) {
  if (!err) return false;
  const code = String(err.code || "");
  if (ON_THE_WAY.test(code)) return false;
  return (
    err.status === 404 || err.status === 501 || /_(?:unavailable|off)$/.test(code)
  );
}

/** Whether a row has everything that was asked for. An older EE may not list a field. */
export const hasFields = (row, input, names) =>
  names.every((name) => row[name] === undefined || row[name] === input[name]);

/**
 * What stands in a card in place of a form or a list that was not read. An
 * empty one would say something that nobody knows, and could be saved over what
 * is there. The reason stands below, with a button to read again.
 */
export function Unread({ error }) {
  return error ? null : (
    <Typography typography="s2" color="text.secondary">
      Loading…
    </Typography>
  );
}

Unread.propTypes = { error: PropTypes.string };

export const sameSet = (a = [], b = []) =>
  a.length === b.length && a.every((item) => b.includes(item));

export function metadataVersionOf(deployment) {
  return Number.isSafeInteger(deployment?.metadataVersion) &&
    deployment.metadataVersion >= 0
    ? deployment.metadataVersion
    : 0;
}

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  const gib = 1024 ** 3;
  const mib = 1024 ** 2;
  if (bytes >= gib) return `${(bytes / gib).toFixed(bytes % gib === 0 ? 0 : 1)} GiB`;
  if (bytes >= mib) return `${Math.round(bytes / mib)} MiB`;
  return `${bytes} B`;
}

export function formatUsdMicros(micros) {
  if (!Number.isFinite(micros)) return "—";
  return `$${(micros / 1_000_000).toFixed(2)}`;
}

export function SettingsCard({ title, description, action, testId, children }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 1.5,
          flexWrap: "wrap",
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography typography="s1" fontWeight={600} color="text.primary">
            {title}
          </Typography>
          {description ? (
            <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
              {description}
            </Typography>
          ) : null}
        </Box>
        {action ? <Box sx={{ flexShrink: 0 }}>{action}</Box> : null}
      </Box>
      {children}
    </Box>
  );
}

SettingsCard.propTypes = {
  title: PropTypes.string.isRequired,
  description: PropTypes.string,
  action: PropTypes.node,
  testId: PropTypes.string,
  children: PropTypes.node,
};

export function RoleReadOnlyNotice({ verb = "change these settings" }) {
  return (
    <Alert severity="info" variant="outlined" data-testid="settings-role-readonly">
      Only owners and admins of the organization can {verb}. You have read-only
      access.
    </Alert>
  );
}

RoleReadOnlyNotice.propTypes = {
  verb: PropTypes.string,
};

export function FeedbackBanners({ error, notice, onRefresh, testIdPrefix }) {
  if (!error && !notice) return null;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {error ? (
        <Alert
          severity="error"
          variant="outlined"
          data-testid={testIdPrefix ? `${testIdPrefix}-error` : undefined}
          action={
            onRefresh ? (
              <Button size="small" color="inherit" onClick={onRefresh}>
                Refresh
              </Button>
            ) : undefined
          }
        >
          {error}
        </Alert>
      ) : null}
      {notice ? (
        <Alert
          severity="success"
          variant="outlined"
          data-testid={testIdPrefix ? `${testIdPrefix}-notice` : undefined}
        >
          {notice}
        </Alert>
      ) : null}
    </Box>
  );
}

FeedbackBanners.propTypes = {
  error: PropTypes.string,
  notice: PropTypes.string,
  onRefresh: PropTypes.func,
  testIdPrefix: PropTypes.string,
};

/**
 * A value to copy. `secret` is for one that is shown only once: it stays out of
 * session recordings.
 */
export function CopyableValue({ label, value, testId, secret = false }) {
  const box = useRef(null);
  // null, "copied" or "failed": what really happened to the last copy.
  const [copy, setCopy] = useState(null);

  const handleCopy = async () => {
    if (!value) return;
    const copied = await copyText(value, box.current);
    setCopy(copied ? "copied" : "failed");
    if (copied) setTimeout(() => setCopy(null), 1600);
  };

  return (
    <Box
      ref={box}
      {...(secret ? replayBlockProps() : {})}
      data-testid={testId}
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1.5,
        px: 1.25,
        py: 0.75,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.default",
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        {label ? (
          <Typography typography="s3" color="text.secondary">
            {label}
          </Typography>
        ) : null}
        <Typography
          typography="s2"
          sx={{
            fontFamily: MONO_FONT,
            overflowWrap: "anywhere",
            whiteSpace: "pre-wrap",
          }}
        >
          {value}
        </Typography>
        <Typography typography="s3" color="status.danger.fg" role="status">
          {copy === "failed" ? COPY_FAILED : ""}
        </Typography>
      </Box>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={handleCopy}
        sx={{ flexShrink: 0 }}
      >
        {copy === "copied" ? "Copied" : "Copy"}
      </Button>
    </Box>
  );
}

CopyableValue.propTypes = {
  label: PropTypes.string,
  value: PropTypes.string.isRequired,
  testId: PropTypes.string,
  secret: PropTypes.bool,
};

/** The second click of a double click comes within this time. */
const DOUBLE_CLICK_MS = 500;

export function ConfirmDangerDialog({
  open,
  title,
  description,
  confirmLabel = "Confirm",
  requireText,
  pending = false,
  error = "",
  onClose,
  onConfirm,
  testId,
}) {
  const [typed, setTyped] = useState("");
  const lossId = React.useId();
  const canSubmit = !pending && (!requireText || typed === requireText);
  // The second half of a double click on the button that asks lands in the
  // question. That can be its last button, beside it the dark page: neither is
  // an answer. A name that has to be typed takes longer anyway.
  const openedAt = useRef(0);
  useLayoutEffect(() => {
    if (open) openedAt.current = Date.now();
  }, [open]);
  const tooSoon = () => Date.now() - openedAt.current < DOUBLE_CLICK_MS;

  const handleClose = (event, reason) => {
    if (pending || (reason === "backdropClick" && tooSoon())) return;
    setTyped("");
    onClose(event, reason);
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth="xs"
      fullWidth
      // Read out with the title: it says what is lost.
      aria-describedby={lossId}
      data-testid={testId}
    >
      <DialogTitle
        sx={{ typography: "m1", fontWeight: 600, overflowWrap: "anywhere" }}
      >
        {title}
      </DialogTitle>
      <DialogContent sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Typography
          id={lossId}
          typography="s2"
          color="text.secondary"
          sx={{ overflowWrap: "anywhere" }}
        >
          {description}
        </Typography>
        {requireText ? (
          <TextField
            size="small"
            autoFocus
            label={`Type "${requireText}" to confirm`}
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            inputProps={{
              "data-testid": testId ? `${testId}-input` : "confirm-danger-input",
              spellCheck: false,
            }}
          />
        ) : null}
        {error ? (
          <Alert severity="error" variant="outlined">
            {error}
          </Alert>
        ) : null}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={handleClose}
          disabled={pending}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="error"
          disabled={!canSubmit}
          onClick={(event) => {
            if (requireText || !tooSoon()) onConfirm(event);
          }}
          data-testid={testId ? `${testId}-submit` : "confirm-danger-submit"}
        >
          {pending ? "Working…" : confirmLabel}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ConfirmDangerDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  confirmLabel: PropTypes.string,
  requireText: PropTypes.string,
  pending: PropTypes.bool,
  error: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
  testId: PropTypes.string,
};

/**
 * A button that takes something away: it asks once and says what is lost.
 * `color` is for a button that also gives something new, like a new secret.
 */
export function DangerButton({
  children,
  title,
  description,
  color = "error",
  disabled = false,
  describedBy,
  onConfirm,
  testId,
}) {
  const [asking, setAsking] = useState(false);
  // The question can still be pressed while it fades out. It is answered once:
  // a double click sends one request, and after Cancel none.
  const open = useRef(false);
  const ask = (next) => {
    open.current = next;
    setAsking(next);
  };
  return (
    <>
      <Button
        size="small"
        variant="outlined"
        color={color}
        disabled={disabled}
        aria-describedby={describedBy}
        onClick={() => ask(true)}
        data-testid={testId}
      >
        {children}
      </Button>
      <ConfirmDangerDialog
        open={asking}
        title={title}
        description={description}
        confirmLabel={children}
        onClose={() => ask(false)}
        onConfirm={() => {
          if (!open.current) return;
          ask(false);
          onConfirm();
        }}
        testId={testId ? `${testId}-dialog` : undefined}
      />
    </>
  );
}

DangerButton.propTypes = {
  /** The label, the same on the button and in the question. */
  children: PropTypes.string.isRequired,
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  color: PropTypes.string,
  disabled: PropTypes.bool,
  /** The ID of the text that says why it cannot be pressed. */
  describedBy: PropTypes.string,
  onConfirm: PropTypes.func.isRequired,
  testId: PropTypes.string,
};
