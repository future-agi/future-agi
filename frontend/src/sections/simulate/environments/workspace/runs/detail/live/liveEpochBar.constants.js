export const LIVE_EPOCH_STEP = Object.freeze({
  VARIATIONS: "variations",
  REPRODUCE: "reproduce",
  DIAGNOSE: "diagnose",
  SEARCH: "search",
  VERIFY: "verify",
});

export const LIVE_EPOCH_STEP_LABEL = Object.freeze({
  [LIVE_EPOCH_STEP.VARIATIONS]: "writing scenario variations",
  [LIVE_EPOCH_STEP.REPRODUCE]: "step 1, reproduce on today's agent",
  [LIVE_EPOCH_STEP.DIAGNOSE]: "step 2, diagnose failures",
  [LIVE_EPOCH_STEP.SEARCH]: "step 3, propose changes",
  [LIVE_EPOCH_STEP.VERIFY]: "step 4, verify changes",
});

export const LIVE_EPOCH_BAR_COPY = Object.freeze({
  regionLabel: "Epoch progress",
  headingForIssue: (issueId) => `Epoch for ${issueId}`,
  headingDefault: "Epoch",
  viewProgress: "View epoch progress",
  separator: " · ",
});

export const LIVE_EPOCH_ICON = "solar:magic-stick-3-linear";

const ALLOWED_URL_PROTOCOLS = new Set(["http:", "https:"]);

function hasControlCharacter(value) {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x1f || code === 0x7f) {
      return true;
    }
  }
  return false;
}

function isSafeAppRelativePath(candidatePath) {
  return (
    candidatePath.startsWith("/") &&
    !candidatePath.startsWith("//") &&
    !candidatePath.includes("\\")
  );
}

export function resolveEpochStepLabel(step) {
  if (typeof step !== "string") {
    return null;
  }
  return Object.prototype.hasOwnProperty.call(LIVE_EPOCH_STEP_LABEL, step)
    ? LIVE_EPOCH_STEP_LABEL[step]
    : null;
}

export function sanitizeEpochUrl(
  rawUrl,
  currentOrigin = typeof window !== "undefined" ? window.location.origin : "",
) {
  if (typeof rawUrl !== "string") {
    return null;
  }

  const trimmedUrl = rawUrl.trim();
  if (!trimmedUrl || hasControlCharacter(trimmedUrl)) {
    return null;
  }

  if (trimmedUrl.startsWith("/")) {
    return isSafeAppRelativePath(trimmedUrl) ? trimmedUrl : null;
  }

  if (!currentOrigin || currentOrigin === "null") {
    return null;
  }

  let parsedUrl;
  try {
    parsedUrl = new URL(trimmedUrl);
  } catch {
    return null;
  }

  if (!ALLOWED_URL_PROTOCOLS.has(parsedUrl.protocol)) {
    return null;
  }

  if (parsedUrl.username || parsedUrl.password) {
    return null;
  }

  if (parsedUrl.origin !== currentOrigin) {
    return null;
  }

  const relativePath = `${parsedUrl.pathname}${parsedUrl.search}${parsedUrl.hash}`;
  return isSafeAppRelativePath(relativePath) ? relativePath : null;
}
