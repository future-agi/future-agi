/* eslint-disable react-refresh/only-export-components */
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";

import { createStepUp } from "./reauth-stepup";

// Future AGI's own top-level dialog for the Console's embed.reauth. It is
// never inside the frame and no credential travels in postMessage. The title
// comes from a fixed map keyed by the closed reason; an unknown reason has no
// title and no dialog (the bridge has already answered it "failed").
export const REAUTH_TITLES = Object.freeze({
  "commands.run": "Run a command in the Console",
});
export const REAUTH_FAILED_LINE =
  "We couldn't confirm it's you. Close this and try again from the Console.";

// {request, dialog}: request({reason, signal}) opens the dialog and settles
// {state: "done", token} | {state: "cancelled"} | {state: "failed"}. An aborted
// signal (the document ended, or the 300 s bound passed) closes the dialog and
// settles nothing; a result that arrives after that is dropped.
export function useReauthPrompt({ stepUp: stepUpOverride } = {}) {
  const stepUp = useMemo(
    () => stepUpOverride ?? createStepUp(),
    [stepUpOverride],
  );
  const [shown, setShown] = useState(null); // {reason, phase}
  const current = useRef(null); // {resolve, controller, detach}

  const end = useCallback(() => {
    const run = current.current;
    current.current = null;
    if (run) {
      run.detach();
      run.controller.abort();
    }
    setShown(null);
  }, []);

  useEffect(
    () => () => {
      const run = current.current;
      current.current = null;
      if (run) {
        run.detach();
        run.controller.abort();
      }
    },
    [],
  );

  const request = useCallback(
    ({ reason, signal } = {}) => {
      if (!Object.hasOwn(REAUTH_TITLES, reason) || current.current) {
        return Promise.resolve({ state: "failed" });
      }
      return new Promise((resolve) => {
        const controller = new AbortController();
        const onAbort = () => {
          if (current.current?.controller === controller) end();
        };
        signal?.addEventListener("abort", onAbort);
        current.current = {
          resolve,
          controller,
          detach: () => signal?.removeEventListener("abort", onAbort),
        };
        setShown({ reason, phase: "choose" });
        if (signal?.aborted) onAbort();
      });
    },
    [end],
  );

  const settle = useCallback(
    (result) => {
      const run = current.current;
      if (!run) return;
      run.resolve(result);
      if (result.state === "failed") {
        run.detach();
        current.current = null;
        setShown((s) => (s ? { ...s, phase: "failed" } : s));
      } else {
        end();
      }
    },
    [end],
  );

  const run = useCallback(
    async (action) => {
      const mine = current.current;
      if (!mine) return;
      setShown((s) => (s ? { ...s, phase: "working" } : s));
      const result = await action(mine.controller.signal);
      // The document ended, or the person closed it, meanwhile: drop it.
      if (current.current !== mine) return;
      settle(result);
    },
    [settle],
  );

  const cancel = useCallback(() => {
    const mine = current.current;
    if (mine) {
      mine.resolve({ state: "cancelled" });
      end();
    } else {
      setShown(null);
    }
  }, [end]);

  const dialog = shown ? (
    <ReauthDialog
      title={REAUTH_TITLES[shown.reason]}
      phase={shown.phase}
      passkey={stepUp.passkeySupported()}
      onPassword={(password) =>
        run((signal) => stepUp.password(password, { signal }))
      }
      onPasskey={() => run((signal) => stepUp.passkey({ signal }))}
      onCancel={cancel}
    />
  ) : null;

  return { request, dialog };
}

export default function ReauthDialog({
  title,
  phase,
  note,
  password: takesPassword = true,
  passkey,
  signInLabel,
  leaving = false,
  onPassword,
  onPasskey,
  onSignIn,
  onCancel,
}) {
  const [password, setPassword] = useState("");
  const working = phase === "working" || leaving;
  const failed = phase === "failed";
  return (
    <ClosableDialog open onClose={onCancel} maxWidth="xs" fullWidth>
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        {title}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <Typography variant="body2" color="text.secondary">
            Confirm it&apos;s you to continue.
          </Typography>
          {failed ? (
            <Typography variant="body2" color="error">
              {REAUTH_FAILED_LINE}
            </Typography>
          ) : (
            <>
              {note && (
                <Typography variant="body2" color="error" role="alert">
                  {note}
                </Typography>
              )}
              {takesPassword && (
                <TextField
                  size="small"
                  label="Password"
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  disabled={working}
                  onChange={(event) => setPassword(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && password && !working) {
                      onPassword(password);
                    }
                  }}
                  fullWidth
                  autoFocus
                />
              )}
              {passkey && (
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled={working}
                  onClick={() => onPasskey()}
                >
                  Use a passkey
                </Button>
              )}
              {onSignIn && (
                <Stack spacing={0.5}>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={working}
                    onClick={() => onSignIn()}
                  >
                    {signInLabel}
                  </Button>
                  <Typography variant="s2" color="text.secondary">
                    Signing in again leaves this page and brings you back to it.
                    Copy what you typed first.
                  </Typography>
                </Stack>
              )}
            </>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onCancel}
        >
          {failed ? "Close" : "Cancel"}
        </Button>
        {!failed && takesPassword && (
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={working || password.length === 0}
            onClick={() => onPassword(password)}
          >
            Confirm
          </Button>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

ReauthDialog.propTypes = {
  title: PropTypes.string.isRequired,
  phase: PropTypes.oneOf(["choose", "working", "failed"]).isRequired,
  /** Why the last try did not work, above the fields for the next one. */
  note: PropTypes.string,
  /** Offer the password field; off for an account that has none. */
  password: PropTypes.bool,
  passkey: PropTypes.bool,
  signInLabel: PropTypes.string,
  /** The new sign-in is opening: nothing else can be started here. */
  leaving: PropTypes.bool,
  onPassword: PropTypes.func.isRequired,
  onPasskey: PropTypes.func.isRequired,
  /** Offer a new sign-in too, named by `signInLabel`; none without it. */
  onSignIn: PropTypes.func,
  onCancel: PropTypes.func.isRequired,
};
