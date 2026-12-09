// The Console's account section (workspace menu, last section) shows the
// signed-in person's name and email; inside the frame it does not know them:
//
//   child -> parent  embed.account.request  {version: 1}
//   parent -> child  embed.account          {version: 1, name, email}
//
// Display only: the Console decides nothing from it. A request with a field
// outside its list or a wrong version is no message. The Console publishes
// these shapes in omega-embed-1.additions.json.
export const ACCOUNT_MESSAGE = Object.freeze({
  request: "embed.account.request",
  account: "embed.account",
});
export const ACCOUNT_VERSION = 1;

const REQUEST_FIELDS = ["type", "version"];

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/** The request as a clean copy, or null when it is not exactly one. */
export function readAccountRequest(data) {
  if (!isRecord(data) || data.type !== ACCOUNT_MESSAGE.request) return null;
  const keys = Object.keys(data).filter((key) => data[key] !== undefined);
  if (
    keys.length !== REQUEST_FIELDS.length ||
    !REQUEST_FIELDS.every((field) => keys.includes(field))
  )
    return null;
  if (data.version !== ACCOUNT_VERSION) return null;
  return { type: data.type, version: ACCOUNT_VERSION };
}

// The contract's bounds: a longer value would void the whole message.
const NAME_MAX = 200;
const EMAIL_MAX = 320;

const text = (value) => (typeof value === "string" ? value.trim() : "");

/**
 * The answer for a signed-in person: their name and email as this page shows
 * them. A missing name falls back to the email's local part; a missing value
 * is "" (never null).
 */
export function accountMessage(user) {
  const email = text(user?.email);
  const name =
    text(user?.name) || (email.includes("@") ? email.split("@")[0] : "");
  return {
    type: ACCOUNT_MESSAGE.account,
    version: ACCOUNT_VERSION,
    name: name.slice(0, NAME_MAX),
    email: email.length > EMAIL_MAX ? "" : email,
  };
}
