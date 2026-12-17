import { isSignInServer } from "../catalog-model";

export const ORG_REMOVAL_SCOPE = "This affects everyone in your organization.";
export const FRESH_SETUP_REMINDER =
  "This starts a fresh setup. If this app's setup was removed before, connecting it again does not restore old sign-ins or tool rules.";

export function reconnectSetupText({ signIn, key } = {}) {
  const prefix = "Connecting again starts a fresh setup.";
  if (signIn && key) {
    return `${prefix} You will need to add a key or sign in again, depending on how you set up the app. Removed sign-ins and tool rules are not restored.`;
  }
  if (signIn)
    return `${prefix} Removed sign-ins and tool rules are not restored.`;
  if (key)
    return `${prefix} You will need to add the key again. Removed tool rules are not restored.`;
  return `${prefix} Removed tool rules are not restored.`;
}

const unsigned = (row) => row?.status === null || row?.status === "revoked";
const hasGrant = (row) => Boolean(row?.status) && row.status !== "revoked";

function methodOf(card, provider) {
  if (
    isSignInServer(card, provider) ||
    card?.start?.reason === "microsoft_coming_soon"
  )
    return "oauth";
  const credential = provider?.credential;
  if (credential?.mode === "none") return "no_auth";
  if (
    credential?.mode === "shared" &&
    ["api_key", "bearer"].includes(credential.kind)
  )
    return "key";
  return "unknown";
}

// The Step 9 classifier describes the organization action and known examples,
// not readiness, other members' grants, or the bounds of the server's DELETE.
export function orgRemovalScope(app, { rawApp, ownRead, oauthSetup } = {}) {
  if (!app) return null;
  const cards = (app.servers || []).map((card) => {
    const provider = app.providers?.find(({ id }) => id === card.provider);
    return { card, provider, method: methodOf(card, provider) };
  });
  const savedOAuth = oauthSetup?.configured === true;
  if (!cards.length && !savedOAuth) return null;

  const own =
    ownRead?.isSuccess && !ownRead.isStale && !ownRead.isFetching
      ? ownRead.data || []
      : [];
  const ownFor = (card) =>
    own.find(({ server_id }) => server_id === card.server_id);
  const coverageGap =
    Array.isArray(rawApp?.servers) &&
    rawApp.servers.some(
      (raw) =>
        !cards.some(
          ({ card }) =>
            card.server_id === raw.server_id && card.provider === raw.provider,
        ),
    );
  const oauth = cards.filter(({ method }) => method === "oauth");
  const shared = oauth.filter(({ card }) => card.credential_mode === "shared");
  const personal = oauth.filter(
    ({ card }) => card.credential_mode !== "shared",
  );
  const ownStored = personal.some(
    ({ card }) =>
      hasGrant(ownFor(card)) ||
      card.accounts?.some(
        (account) => account.mine === true && hasGrant(account),
      ),
  );
  const sharedStored = shared.some(
    ({ card }) =>
      card.connected === true ||
      card.accounts?.some(
        (account) => account.scope === "shared" && hasGrant(account),
      ),
  );
  const configureOAuth =
    savedOAuth ||
    oauth.some(({ provider }) => provider?.connect?.configure_oauth === true);
  const signIn = oauth.length > 0 || savedOAuth;
  const key = cards.some(({ method }) => method === "key");
  const checkedUnsigned =
    !coverageGap &&
    !ownStored &&
    !sharedStored &&
    configureOAuth &&
    cards.length > 0 &&
    cards.every(({ card, provider, method }) => {
      const row = ownFor(card);
      return (
        method === "oauth" &&
        provider?.connect?.configure_oauth === true &&
        card.credential_mode === "per_user" &&
        unsigned(row) &&
        row.connected !== true &&
        row.cleanup_pending !== true &&
        row.start?.reason !== "cleanup_pending"
      );
    });
  const knownSimple =
    !coverageGap &&
    !savedOAuth &&
    cards.length > 0 &&
    cards.every(({ method }) => method === "key" || method === "no_auth");
  const actionClass = knownSimple
    ? "key_or_no_auth"
    : checkedUnsigned
      ? "setup_only"
      : "everyone";
  const label = knownSimple
    ? "Disconnect app"
    : checkedUnsigned
      ? "Remove setup"
      : "Disconnect for everyone";
  const confirm = checkedUnsigned ? "Remove setup for everyone" : label;
  const title = knownSimple
    ? `Disconnect ${app.name}?`
    : checkedUnsigned
      ? `Remove the organization's setup for ${app.name}?`
      : `Disconnect ${app.name} for everyone?`;
  const examples = [];
  if (signIn) {
    examples.push(
      ownStored
        ? `Everyone’s gateway sign-ins for ${app.name}, including yours.`
        : `Any gateway sign-ins people made for ${app.name}.`,
    );
    if (shared.length)
      examples.push(
        sharedStored
          ? `The organization’s shared gateway sign-in for ${app.name}.`
          : `Any shared gateway sign-in for ${app.name}.`,
      );
  }
  if (configureOAuth)
    examples.push(`The organization's OAuth setup for ${app.name}.`);
  if (key) {
    const vendor = app.vendor?.name || app.name;
    examples.push(
      `Future AGI removes the stored key. This does not revoke it at ${vendor}. To revoke it, use your ${vendor} account settings.`,
    );
  }
  return {
    actionClass,
    label,
    confirm,
    title,
    examples,
    signIn,
    key,
    serverIds: cards.map(({ card }) => card.server_id).filter(Boolean),
  };
}
