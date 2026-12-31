import { isUncertain } from "src/sections/omega/deployments/api/idempotency";
import { isFeatureUnavailable } from "src/sections/omega/deployments/detail/settings/SettingsPrimitives";

/** The only rights the server lets the Slack app have. */
export const SLACK_SCOPES = ["chat:write", "channels:read", "groups:read"];

export const isBotToken = (value) => /^xoxb-\S+$/.test(value);

export const NOT_A_BOT_TOKEN =
  "This is not a bot token. Copy the Bot User OAuth Token, it starts with xoxb-.";

const ADMINS_ONLY =
  "Only owners and admins of the organization can change the Slack connection.";
const REASONS = {
  slack_token_refused: NOT_A_BOT_TOKEN,
  slack_auth_refused:
    "Slack did not accept this token. Check that you copied all of it, and that the app is installed in your Slack workspace.",
  slack_unavailable: "Slack did not answer. Try again in a moment.",
  session_required:
    "Only a person who is signed in can change this. Sign in again and try once more.",
  omega_reauthentication_required:
    "Future AGI needs a recent check that it's you. Confirm it's you, then try again.",
  role_forbidden: ADMINS_ONLY,
  product_not_admitted:
    "Slack cannot be connected in this workspace: the connection belongs to the Omega Console, which this workspace does not have. Ask the person who runs Future AGI for your team.",
  product_paused:
    "The Omega Console is paused, so the Slack connection cannot be changed now. Try again later.",
};

/** Slack said no before anything was stored. */
const NOTHING_CHANGED = new Set(["slack_unavailable", "product_paused"]);

/** Whether the change may be made although no clear answer came. */
export const mayBeChanged = (error) =>
  isUncertain(error) && !NOTHING_CHANGED.has(error?.code);

/** Why the connection could not be read or changed, in words. */
export function slackProblem(error) {
  const code = error?.code ?? "";
  if (code === "slack_scopes_refused") {
    const extra = (error.detail?.scopes ?? []).filter(
      (scope) => typeof scope === "string",
    );
    return `This Slack app may do more than these messages need. Leave it only ${SLACK_SCOPES.join(", ")}${
      extra.length > 0 ? ` (now it also has ${extra.join(", ")})` : ""
    }, install it again in Slack and paste the token.`;
  }
  if (Object.hasOwn(REASONS, code)) return REASONS[code];
  if (isFeatureUnavailable(error))
    return "This server cannot send messages about deployments to Slack.";
  return error?.message || "The Slack connection could not be reached.";
}

const REFUSALS = {
  not_in_channel:
    "Slack refused the last message: the app is not in that channel. Invite it there.",
  channel_not_found:
    "Slack refused the last message: the channel is gone, or the app may not see it.",
  is_archived: "Slack refused the last message: the channel is archived.",
};

/** What is wrong with a connection that is there, or null. */
export function slackWarning(status) {
  if (!status?.connected) return null;
  if (status.needsToken)
    return "Slack no longer accepts the stored token, so no message arrives. An owner or admin has to save a new one.";
  return Object.hasOwn(REFUSALS, status.lastRefusal ?? "")
    ? REFUSALS[status.lastRefusal]
    : null;
}
