import {
  canRetryFailure,
  failureText,
  isReadingFailure,
} from "./versionLabels";

// What the person does about a preflight check that didn't pass. `action` is
// one of: retry, newVersion, keys, pickVersion, agents, definition, or null
// when nothing on our side fixes it (the text then says who to ask).
export const FIX = {
  RETRY: "retry",
  NEW_VERSION: "newVersion",
  KEYS: "keys",
  PICK_VERSION: "pickVersion",
  AGENTS: "agents",
  DEFINITION: "definition",
};

// Actions that change the agent, so a viewer or a managed agent can't take them.
export const EDIT_FIXES = new Set([FIX.RETRY, FIX.NEW_VERSION, FIX.KEYS]);

const CONTACT = "If this keeps happening, contact support.";
// The backend's message as a sentence, so more can follow it.
export const sentence = (message) =>
  String(message ?? "").replace(/\.?\s*$/, ".");

const CONNECTION_TEXT = {
  phone_number_invalid:
    "The phone number must start with + and the country code, for example +14155550123. Add a version with the number fixed.",
  livekit_phone_number_invalid:
    "This LiveKit agent has a phone number set. Connect the number as a phone agent instead.",
  phone_dialer_config_invalid:
    "Dialer and LiveKit settings are set by us. Add a version without them.",
};

const KEY_CODES = new Set(["credentials_missing", "credentials_rejected"]);

const keyText = (failure, label) => {
  if (failure.code === "credentials_missing" && failure.missing.length) {
    return `${label} has no value for ${failure.missing.join(", ")}. Add it below.`;
  }
  if (failure.invalid.length) {
    return `The provider rejected ${failure.invalid.join(", ")}. Paste new values below.`;
  }
  return failureText(failure);
};

function versionFix(check, ctx) {
  const { versionId, version, newVersion, hasOtherVersion } = ctx;
  if (check.status === "in_progress") {
    return {
      text: `${version?.label ?? "This version"} is still being checked. This updates on its own.`,
      action: null,
    };
  }
  if (!versionId) {
    return newVersion
      ? {
          text: "This agent has no version yet. Make one, then build.",
          action: FIX.NEW_VERSION,
        }
      : { text: `${sentence(check.message)} ${CONTACT}`, action: null };
  }
  const { label, check: state, checkFailure: failure } = version ?? {};
  // Until the version's own read arrives, or while it is checked again (the
  // two reads refresh apart), the message is all there is.
  if (!version || state === "pending")
    return { text: check.message, action: null };
  if (state === null) {
    return newVersion
      ? {
          text: `${label} was saved before versions were checked, so it can't be built. Make a new version.`,
          action: FIX.NEW_VERSION,
        }
      : { text: `${sentence(check.message)} ${CONTACT}`, action: null };
  }
  if (state === "passed" || state === "legacy") {
    // A blocked check on a passed version means the agent isn't connected,
    // unless the check is stale and still refreshing.
    if (ctx.fetching) return { text: check.message, action: null };
    return {
      text: "This agent isn't connected on the Agents page, so its versions can't be built here. Connect it there.",
      action: FIX.AGENTS,
    };
  }
  if (state !== "failed") {
    return hasOtherVersion
      ? {
          text: `${sentence(check.message)} Pick another version above.`,
          action: FIX.PICK_VERSION,
        }
      : newVersion
        ? {
            text: `${sentence(check.message)} Make a new version.`,
            action: FIX.NEW_VERSION,
          }
        : { text: `${sentence(check.message)} ${CONTACT}`, action: null };
  }
  if (!failure || canRetryFailure(failure)) {
    return {
      text: failure ? failureText(failure) : check.message,
      action: FIX.RETRY,
      label: isReadingFailure(failure) ? "Retry read" : "Retry check",
    };
  }
  if (KEY_CODES.has(failure.code)) {
    return {
      text: keyText(failure, label),
      action: FIX.KEYS,
      label: "Add credentials",
    };
  }
  if (failure.code === "channel_changed") {
    return { text: failureText(failure), action: FIX.AGENTS };
  }
  if (failure.code === "archive_artifact_missing" && newVersion) {
    return {
      text: "The uploaded code has expired. Upload it again.",
      action: FIX.NEW_VERSION,
    };
  }
  if (CONNECTION_TEXT[failure.code] && newVersion) {
    return { text: CONNECTION_TEXT[failure.code], action: FIX.NEW_VERSION };
  }
  if (failure.code === "agent_type_unsupported") {
    return {
      text: `${failureText(failure)} Contact support if you need it.`,
      action: null,
    };
  }
  return { text: `${failureText(failure)} ${CONTACT}`, action: null };
}

/**
 * The plain words and the one next step for a check that isn't verified.
 * `ctx`: versionId (the version checked), version (its read, or null while
 * loading), newVersion (`newVersionAction` of the agent when it can make a new
 * version here), hasOtherVersion (another ready version to pick), keysShown
 * (the keys form is on screen), rejected (key names the provider rejected),
 * fetching (the preflight is refreshing).
 */
export function checkFix(check, ctx) {
  if (check.status === "ok") return { text: check.message, action: null };
  const { newVersion, hasOtherVersion, keysShown, version } = ctx;
  switch (check.name) {
    case "version":
      return versionFix(check, ctx);
    case "code":
      if (newVersion?.kind === "upload") {
        return {
          text: "The uploaded code has expired. Upload it again.",
          action: FIX.NEW_VERSION,
        };
      }
      if (newVersion?.kind === "sync") {
        return {
          text: "No commit is pinned yet. Sync the agent to pin one.",
          action: FIX.NEW_VERSION,
        };
      }
      return { text: `${sentence(check.message)} ${CONTACT}`, action: null };
    case "credentials":
      return hasOtherVersion
        ? {
            text: "This version was saved before credentials were kept with versions. Pick a newer version above.",
            action: FIX.PICK_VERSION,
          }
        : { text: check.message, action: newVersion ? FIX.NEW_VERSION : null };
    case "keys":
      return keysShown
        ? {
            text: `The provider rejected ${ctx.rejected.join(", ")}. Paste new values below.`,
            action: FIX.KEYS,
            label: "Replace keys",
          }
        : { text: check.message, action: FIX.KEYS, label: "Replace keys" };
    case "values":
      return {
        text: check.message,
        action: keysShown ? FIX.KEYS : null,
        label: "Add values",
      };
    case "found_check":
      // What was found is only worth checking once the reading finished.
      if (version?.check === "failed" || version?.check === "pending") {
        return {
          text: `Once ${version.label} reads without errors, check what we found on the Definition tab.`,
          action: null,
        };
      }
      return {
        text: "Check what we found about this agent on the Definition tab before building.",
        action: FIX.DEFINITION,
      };
    default:
      if (CONNECTION_TEXT[check.name] && newVersion) {
        return { text: CONNECTION_TEXT[check.name], action: FIX.NEW_VERSION };
      }
      return { text: `${sentence(check.message)} ${CONTACT}`, action: null };
  }
}

export const FIX_LABEL = {
  [FIX.RETRY]: "Retry check",
  [FIX.KEYS]: "Add credentials",
  [FIX.PICK_VERSION]: "Pick another version",
  [FIX.AGENTS]: "Open Agents",
  [FIX.DEFINITION]: "Review what we found",
};
