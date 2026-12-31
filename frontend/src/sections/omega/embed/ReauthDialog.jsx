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

import { SOCIAL_PROVIDER_NAMES } from "src/auth/provider-sign-in";
import { ClosableDialog } from "src/components/custom-dialog";
import { paths } from "src/routes/paths";

import { createStepUp, readStepUpMethods } from "./reauth-stepup";

// Future AGI's own top-level dialog for the Console's embed.reauth. It is
// never inside the frame and no credential travels in postMessage. The title
// comes from a fixed map keyed by the closed reason; an unknown reason has no
// title and no dialog (the bridge has already answered it "failed").
export const REAUTH_TITLES = Object.freeze({
  "commands.run": "Run a command in the Console",
});
const REAUTH_NEEDS = Object.freeze({
  "commands.run":
    "Running a command needs a check with a passkey or your password.",
});
export const REAUTH_FAILED_LINE =
  "We couldn't confirm it's you. Close this and try again from the Console.";

// The account could not be read: offer everything, and the step-up decides.
const ANY_METHOD = Object.freeze({
  password: true,
  passkey: true,
  provider: null,
});

// What the dialog says and offers. Someone who signs in with Google, GitHub or
// Microsoft can have neither a password nor a passkey. Signing in there again
// is not a step-up, so the dialog does not offer it: a passkey is the way.
function describeWays({ reason, methods, passkeySupported }) {
  const { password, provider } = methods;
  const passkey = methods.passkey && passkeySupported;
  if (passkey || (password && !provider)) return { password, passkey };
  if (password) {
    // An older social account can hold a password its owner never chose.
    return {
      password,
      passkey,
      settingsNote: passkeySupported
        ? "Don't know your password? Add a passkey in your profile settings, then come back to this tab."
        : undefined,
    };
  }
  const needs = REAUTH_NEEDS[reason];
  if (!passkeySupported) {
    return {
      password,
      passkey,
      explanation: `${needs} Your account has no password, and this browser can't use passkeys. Open the Console in a browser that can.`,
    };
  }
  const name = SOCIAL_PROVIDER_NAMES[provider];
  return {
    password,
    passkey,
    explanation: name
      ? `${needs} You sign in with ${name}, and your account has neither yet.`
      : `${needs} Your account has neither yet.`,
    settingsNote:
      "Add a passkey there, then come back to this tab to confirm with it. You'll also be asked for it when you sign in. If this closes before you're back, run the command again.",
  };
}

const openProfileSettings = () =>
  window.open(paths.dashboard.settings.root, "_blank", "noopener,noreferrer");

// {request, dialog}: request({reason, signal}) opens the dialog and settles
// {state: "done", token} | {state: "cancelled"} | {state: "failed"}. An aborted
// signal (the document ended, or the 300 s bound passed) closes the dialog and
// settles nothing; a result that arrives after that is dropped.
export function useReauthPrompt({
  stepUp: stepUpOverride,
  readMethods = readStepUpMethods,
} = {}) {
  const stepUp = useMemo(
    () => stepUpOverride ?? createStepUp(),
    [stepUpOverride],
  );
  const [shown, setShown] = useState(null); // {reason, phase, methods}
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

  // Reads what this account can confirm with. The first answer opens the
  // choice; a later one only replaces it while nothing is being checked.
  const learn = useCallback(async () => {
    const mine = current.current;
    if (!mine || mine.reading) return;
    mine.reading = true;
    let methods = null;
    try {
      const read = await readMethods();
      if (typeof read?.password === "boolean") {
        methods = {
          password: read.password,
          passkey: read.passkey === true,
          provider: read.provider ?? null,
        };
      }
    } catch {
      methods = null;
    }
    mine.reading = false;
    if (current.current !== mine) return;
    setShown((s) => {
      if (s?.phase === "checking") {
        return { ...s, phase: "choose", methods: methods ?? ANY_METHOD };
      }
      return s?.phase === "choose" && methods ? { ...s, methods } : s;
    });
  }, [readMethods]);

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
        setShown({ reason, phase: "checking", methods: ANY_METHOD });
        if (signal?.aborted) onAbort();
        else learn();
      });
    },
    [end, learn],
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

  const passkeySupported = Boolean(shown) && stepUp.passkeySupported();
  const ways = shown && describeWays({ ...shown, passkeySupported });

  // Back on this tab, maybe with the passkey just added in the settings.
  const canGainPasskey =
    shown?.phase === "choose" && passkeySupported && !ways.passkey;
  useEffect(() => {
    if (!canGainPasskey) return undefined;
    const look = () => {
      if (document.visibilityState === "visible") learn();
    };
    document.addEventListener("visibilitychange", look);
    window.addEventListener("focus", look);
    return () => {
      document.removeEventListener("visibilitychange", look);
      window.removeEventListener("focus", look);
    };
  }, [canGainPasskey, learn]);

  const dialog = shown ? (
    <ReauthDialog
      title={REAUTH_TITLES[shown.reason]}
      phase={shown.phase}
      explanation={ways.explanation}
      password={ways.password}
      passkey={ways.passkey}
      settingsNote={ways.settingsNote}
      onOpenSettings={ways.settingsNote ? openProfileSettings : undefined}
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
  explanation = "Confirm it's you to continue.",
  note,
  password: takesPassword = true,
  passkey,
  settingsNote,
  signInLabel,
  leaving = false,
  onPassword,
  onPasskey,
  onSignIn,
  onOpenSettings,
  onCancel,
}) {
  const [password, setPassword] = useState("");
  const working = phase === "working" || leaving;
  const failed = phase === "failed";
  const checking = phase === "checking";
  return (
    // Once the provider is opening there is nothing left to cancel: closing
    // this would not stop the sign-out that follows.
    <ClosableDialog
      open
      onClose={leaving ? undefined : onCancel}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        {title}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <Typography variant="body2" color="text.secondary" role="status">
            {checking ? "Checking how you can confirm it's you…" : explanation}
          </Typography>
          {failed && (
            <Typography variant="body2" color="error">
              {REAUTH_FAILED_LINE}
            </Typography>
          )}
          {!failed && !checking && (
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
              {onOpenSettings && (
                <Stack spacing={0.5}>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={working}
                    onClick={() => onOpenSettings()}
                  >
                    Open profile settings
                  </Button>
                  <Typography variant="s2" color="text.secondary">
                    {settingsNote}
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
          disabled={leaving}
          onClick={onCancel}
        >
          {failed ? "Close" : "Cancel"}
        </Button>
        {!failed && !checking && takesPassword && (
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
  phase: PropTypes.oneOf(["checking", "choose", "working", "failed"])
    .isRequired,
  /** What this is for, or why this account cannot confirm yet. */
  explanation: PropTypes.string,
  /** Why the last try did not work, above the fields for the next one. */
  note: PropTypes.string,
  /** Offer the password field; off for an account that has none. */
  password: PropTypes.bool,
  passkey: PropTypes.bool,
  /** Below the way to the profile settings: what to do there. */
  settingsNote: PropTypes.string,
  signInLabel: PropTypes.string,
  /** The new sign-in is opening: nothing else can be started or cancelled. */
  leaving: PropTypes.bool,
  onPassword: PropTypes.func.isRequired,
  onPasskey: PropTypes.func.isRequired,
  /** Offer a new sign-in too, named by `signInLabel`; none without it. */
  onSignIn: PropTypes.func,
  /** Offer the profile settings, where a passkey is added; none without it. */
  onOpenSettings: PropTypes.func,
  onCancel: PropTypes.func.isRequired,
};
