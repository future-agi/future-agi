// Omega wants a recent check that it's this person. What they can do about it
// depends on their session (console/use-console-reauth.jsx names the four
// ways). These words are for the tabs: they say "this page", so one set fits
// Deployments, Sandboxes, Agents and the Slack settings. `title` and `body`
// stand where nothing is loaded yet, `notice` above a page that is open.
export const REAUTH_COPY = Object.freeze({
  prompt: {
    title: "Confirm it's you to open this page",
    body: "You're still signed in. This page needs a recent check of your password or passkey.",
    notice: "Confirm it's you to keep using this page. You won't leave it.",
    action: "Confirm it's you",
  },
  "add-method": {
    title: "Sign in again, or add a passkey",
    body: "This page needs a recent sign-in check, and your account has no password or passkey that works in this browser. If you use Google, GitHub or Microsoft to sign in, sign in again and you'll come back here. Or add a passkey in your profile settings, then come back to this tab.",
    notice:
      "This page needs a recent sign-in check. If you use Google, GitHub or Microsoft, sign in again; that leaves this page, so copy what you typed first. Or add a passkey in your profile settings, then come back to this tab.",
    action: "Open profile settings",
    signInAgain: "Sign in again",
  },
  organization: {
    title: "This sign-in can't open this page",
    body: "You're signed in, but not in a way this page accepts, for example through your organization's single sign-on or a password reset link. Sign in with your own Future AGI password or passkey and you'll come back here.",
    notice:
      "This page needs a sign-in with your own Future AGI password or passkey. Signing in leaves this page, so copy what you typed first.",
    action: "Sign in another way",
  },
  support: {
    title: "A support session can't open this page",
    body: "Future AGI support started this session. This page opens only for a person who signed in themselves.",
    notice:
      "A support session can't use this page. Signing in leaves this page, so copy what you typed first.",
    action: "Sign in as yourself",
  },
});

export const REAUTH_PROMPT = Object.freeze({
  title: "Confirm it's you",
  failed:
    "We couldn't confirm it's you. Try again. After several tries, wait ten minutes first.",
});
