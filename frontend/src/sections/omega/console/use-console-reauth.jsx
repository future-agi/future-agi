// The Console's key was refused because Future AGI last checked the person's
// password or passkey too long ago, or never in this session. They are still
// signed in, so this is not a sign-out: they confirm it's them, here, and the
// Console goes on.
//
// Not every session can do that, and the page says which one this is:
// - "prompt": the re-confirm dialog, with the methods the account has;
// - "add-method": the account has no password or passkey to confirm with;
// - "organization": a single sign-on or organization-bound session. The
//   exchange never accepts one, so only another sign-in opens the Console;
// - "support": a session support started for the user.
// The step-up status names the first, second and last, and refuses a single
// sign-on session by code. A session that passed the step-up and is refused
// all the same is an organization's too.
//
// Deployments, Sandboxes and Agents ask the same way, in their own words
// (shared/reauth/OmegaReauth.jsx).
import React, { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { signOutToSignIn } from "src/auth/sign-out";
import { paths } from "src/routes/paths";
import ReauthDialog from "src/sections/omega/embed/ReauthDialog";
import {
  createStepUp,
  readStepUpMethods,
} from "src/sections/omega/embed/reauth-stepup";

import { REAUTH_COPY, REAUTH_PROMPT } from "./console-copy";
import { MINT_STATE, createAssertionMinter } from "./session-assertion";

export const REAUTH_WAY = Object.freeze({
  PROMPT: "prompt",
  ADD_METHOD: "add-method",
  ORGANIZATION: "organization",
  SUPPORT: "support",
});

const WAY_OF_REFUSAL = {
  saml_scoped_session: REAUTH_WAY.ORGANIZATION,
  support_session: REAUTH_WAY.SUPPORT,
};

const { passkeySupported } = createStepUp();
const mintOne = createAssertionMinter();

// How this person can confirm. An answer that says nothing (no network, an
// older server) offers the prompt; the step-up itself then decides.
async function readWay() {
  try {
    const methods = await readStepUpMethods();
    const password = methods.password === true;
    const passkey = methods.passkey === true && passkeySupported();
    return password || passkey
      ? { way: REAUTH_WAY.PROMPT, password, passkey }
      : { way: REAUTH_WAY.ADD_METHOD };
  } catch (error) {
    const code = error?.code ?? error?.response?.data?.code;
    return Object.hasOwn(WAY_OF_REFUSAL, code)
      ? { way: WAY_OF_REFUSAL[code] }
      : ANY_METHOD();
  }
}

const ANY_METHOD = () => ({
  way: REAUTH_WAY.PROMPT,
  password: true,
  passkey: passkeySupported(),
});

/**
 * @param {object} options
 * @param {boolean} options.needed  the exchange asks for a confirmation
 * @param {boolean} options.open  the Console is open: the prompt comes by itself
 * @param {boolean} [options.stepUpOpen]  the Console's own step-up dialog is
 *   open; it renews the same sign-in, so this prompt stays away
 * @param {(options: {count: number}) => Promise<object>} [options.mintAssertion]
 * @param {() => void} options.onConfirmed  keys can be minted again
 * @param {object} [options.copy]  the words for each way; one with
 *   `signInAgain` also offers a new sign-in, as `secondaryAction`
 * @param {{title: string, failed: string}} [options.prompt]  the dialog's words
 * @param {string} [options.testId]
 * @returns {{ way: string | null, copy: object, action: object,
 *   secondaryAction: object | null, dialog: React.ReactNode, signIn: () => void }}
 *   `way` is null until it is known.
 */
export function useConsoleReauth({
  needed,
  open,
  stepUpOpen = false,
  mintAssertion = mintOne,
  onConfirmed,
  copy: copyOf = REAUTH_COPY,
  prompt: promptWords = REAUTH_PROMPT,
  testId = "omega-console-reauth",
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const { logout } = useSafeAuthContext();
  const [known, setKnown] = useState(null);
  // null (closed) or { phase, note } of the dialog.
  const [prompt, setPrompt] = useState(null);
  const running = useRef(null);
  // The exchange still refused after a passed step-up. The step-up status does
  // not know that and would offer the prompt again.
  const promptIsUseless = useRef(false);
  // The person opened the prompt before the status was here; it does not come
  // a second time by itself.
  const askedFor = useRef(false);
  const latest = useRef({});
  latest.current = {
    promptsItself: open && !stepUpOpen,
    mintAssertion,
    onConfirmed,
  };

  const close = useCallback(() => {
    running.current?.abort();
    running.current = null;
    setPrompt(null);
  }, []);

  useEffect(() => {
    if (!needed) return undefined;
    let over = false;
    const learn = (next) => {
      if (over || promptIsUseless.current) return;
      setKnown(next);
      // A prompt opened before this was known cannot help this session.
      if (next.way !== REAUTH_WAY.PROMPT) close();
    };
    readWay().then((next) => {
      learn(next);
      if (over || askedFor.current || next.way !== REAUTH_WAY.PROMPT) return;
      if (latest.current.promptsItself) setPrompt({ phase: "choose" });
    });
    // Back on this tab: another one may have confirmed this session, or added
    // a passkey, meanwhile.
    const look = async () => {
      if (document.visibilityState !== "visible" || running.current) return;
      try {
        await latest.current.mintAssertion({ count: 1 });
        if (!over) latest.current.onConfirmed();
      } catch (error) {
        if (error?.state !== MINT_STATE.REAUTH) return;
        if (promptIsUseless.current) return;
        learn(await readWay());
      }
    };
    document.addEventListener("visibilitychange", look);
    return () => {
      over = true;
      document.removeEventListener("visibilitychange", look);
      close();
      promptIsUseless.current = false;
      askedFor.current = false;
      setKnown(null);
    };
  }, [needed, close]);

  useEffect(() => {
    if (stepUpOpen) close();
  }, [stepUpOpen, close]);

  // The step-up, then one exchange to see that it opens the Console. That key
  // is not used and simply expires.
  const confirm = async (check) => {
    const run = new AbortController();
    running.current = run;
    setPrompt({ phase: "working" });
    let exchanged = null;
    const stepUp = createStepUp({
      mint: async () => {
        try {
          const minted = await mintAssertion({ count: 1 });
          exchanged = "minted";
          return minted;
        } catch (error) {
          exchanged = error?.state ?? MINT_STATE.UNAVAILABLE;
          throw error;
        }
      },
    });
    await check(stepUp, { signal: run.signal });
    if (running.current !== run) return;
    running.current = null;
    if (exchanged === null) {
      setPrompt({ phase: "choose", note: promptWords.failed });
      return;
    }
    setPrompt(null);
    if (exchanged === MINT_STATE.REAUTH) {
      promptIsUseless.current = true;
      setKnown({ way: REAUTH_WAY.ORGANIZATION });
      return;
    }
    // Confirmed. Any other refusal is about something else, and the Console's
    // next key says what.
    onConfirmed();
  };

  // Signs out first: the sign-in page sends a signed-in person straight back.
  const signIn = () =>
    signOutToSignIn(logout, navigate, {
      returnTo: `${location.pathname}${location.search}${location.hash}`,
    });

  const { way, password, passkey } = known ?? ANY_METHOD();
  const copy = copyOf[way];
  const act = {
    [REAUTH_WAY.PROMPT]: () => {
      askedFor.current = true;
      setPrompt({ phase: "choose" });
    },
    [REAUTH_WAY.ADD_METHOD]: () =>
      window.open(
        paths.dashboard.settings.root,
        "_blank",
        "noopener,noreferrer",
      ),
  };

  return {
    way: known?.way ?? null,
    copy,
    action: { label: copy.action, onClick: act[way] ?? signIn, testId },
    secondaryAction: copy.signInAgain
      ? { label: copy.signInAgain, onClick: signIn }
      : null,
    signIn,
    dialog:
      needed && prompt ? (
        <ReauthDialog
          title={promptWords.title}
          phase={prompt.phase}
          note={prompt.note}
          password={password}
          passkey={passkey}
          onPassword={(value) =>
            confirm((stepUp, context) => stepUp.password(value, context))
          }
          onPasskey={() =>
            confirm((stepUp, context) => stepUp.passkey(context))
          }
          onCancel={close}
        />
      ) : null,
  };
}
