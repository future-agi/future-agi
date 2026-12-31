// Omega wants a recent check that it's this person. What they can do about it
// depends on their session (console/use-console-reauth.jsx names the five
// ways). These words are for the tabs: they say "this page", so one set fits
// Deployments, Sandboxes, Agents and the Slack settings. `title` and `body`
// stand where nothing is loaded yet, `notice` above a page that is open. `other`
// is the second button; a social session's first one names its provider. The
// prompt has no second one: these stand beside half-filled forms, and the
// dialog itself offers a new sign-in.
export const REAUTH_COPY = Object.freeze({
  prompt: {
    title: "Confirm it's you to open this page",
    body: "You're still signed in. This page needs a recent check that it's you. Confirm here, or sign in again and you'll come back.",
    notice: "Confirm it's you to keep using this page. You won't leave it.",
    action: "Confirm it's you",
  },
  social: {
    title: "Sign in again to open this page",
    body: "You're still signed in. This page also needs a recent sign-in. Sign in again and you'll come back here.",
    notice:
      "This page needs a recent sign-in. Signing in again leaves this page and brings you back, so copy what you typed first.",
    other: "Confirm another way",
  },
  "add-method": {
    title: "Sign in again to open this page",
    body: "You're still signed in. This page also needs a recent sign-in. Sign in again and you'll come back here. To confirm without leaving it next time, add a passkey in your profile settings.",
    notice:
      "This page needs a recent sign-in. Signing in again leaves this page and brings you back, so copy what you typed first. Or add a passkey in your profile settings, then come back to this tab.",
    action: "Sign in again",
    other: "Open profile settings",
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
