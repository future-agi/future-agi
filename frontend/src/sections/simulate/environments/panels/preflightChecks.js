// Server checks the credential rows (requirements and live probes) already show.
const CREDENTIAL_CHECKS = new Set([
  "credentials_present",
  "credential_files",
  "credentials_valid",
  "provider_target",
  "phone_routing",
]);

// The checks preflight failed that the credential report doesn't already show.
export const failedServerChecks = (result, credentialFailed) =>
  (result?.checks || []).filter(
    (check) =>
      check.status === "failed" &&
      !(credentialFailed && CREDENTIAL_CHECKS.has(check.id)),
  );

// Ids build forms give the fields preflight can send the user back to.
export const PREFLIGHT_FIELD = {
  key: "preflight-field-key",
  secret: "preflight-field-secret",
  livekitUrl: "preflight-field-livekit-url",
  agent: "preflight-field-agent",
  repo: "preflight-field-repo",
  upload: "preflight-field-upload",
  phone: "preflight-field-phone",
  agentKeys: "preflight-field-agent-keys",
};

// Names the forms send their own fields under (prepareSourceForBuild).
const FIELD_OF_NAME = {
  VAPI_API_KEY: PREFLIGHT_FIELD.key,
  RETELL_API_KEY: PREFLIGHT_FIELD.key,
  LIVEKIT_API_KEY: PREFLIGHT_FIELD.key,
  LIVEKIT_API_SECRET: PREFLIGHT_FIELD.secret,
  LIVEKIT_URL: PREFLIGHT_FIELD.livekitUrl,
  LIVEKIT_AGENT_NAME: PREFLIGHT_FIELD.agent,
};

// Checks about the values they name: those values' own inputs come first.
const VALUE_CHECKS = new Set([
  "credentials_present",
  "credentials_valid",
  "credential_files",
  "connected_agent_keys",
]);

const FIELDS_OF_CHECK = {
  credentials_present: [PREFLIGHT_FIELD.key],
  credentials_valid: [PREFLIGHT_FIELD.key],
  connected_agent_keys: [PREFLIGHT_FIELD.agentKeys],
  provider_target: [PREFLIGHT_FIELD.agent],
  phone_routing: [PREFLIGHT_FIELD.phone],
  source: [PREFLIGHT_FIELD.repo, PREFLIGHT_FIELD.upload],
  prebuild_gate: [PREFLIGHT_FIELD.repo, PREFLIGHT_FIELD.upload],
};

// Where the check can be fixed, best first. The form on screen may have none of them.
export const fieldsOfCheck = (check) => {
  if (!check) return [];
  const names = check.missing || [];
  // The "values to update" and agent keys inputs a drawer form shows for each named value.
  const byName = names.flatMap((name) => [
    `value-to-update-${name}`,
    `value-file-${name}`,
    `env-value-${name}`,
    `agent-key-${name}`,
    FIELD_OF_NAME[name],
  ]);
  const own = FIELDS_OF_CHECK[check.id] || [];
  // A named value the form has no field for must not fall back to the provider key field.
  const fallback =
    names.length && check.id !== "connected_agent_keys" ? [] : own;
  const fields = VALUE_CHECKS.has(check.id)
    ? [...byName, ...fallback]
    : [...own, ...byName];
  return fields.filter(Boolean);
};

// The check a live probe row feeds, sorted the way the server sorts probes into checks.
const checkIdOfProbe = (provider = "") =>
  provider.endsWith("_target")
    ? "provider_target"
    : provider === "livekit_routing"
      ? "phone_routing"
      : "credentials_valid";

const ACTIONABLE_CHECK_STATUSES = new Set(["failed", "block", "warn"]);

export const checkOfProbe = (result, probe) =>
  (result?.checks || []).find(
    (check) =>
      ACTIONABLE_CHECK_STATUSES.has(check.status) &&
      check.id === checkIdOfProbe(probe.provider),
  ) || null;

// Every failed check's fields in order, for the headline to take the first one on the form.
export const fixFields = (result) => {
  const checks = result?.checks || [];
  const failing = checks.filter(
    (check) => check.status === "failed" || check.status === "block",
  );
  const warnings = checks.filter((check) => check.status === "warn");
  return [...failing, ...warnings].flatMap(fieldsOfCheck);
};

export function goToField(id) {
  const field = document.getElementById(id);
  if (!field) return;
  const still = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  field.scrollIntoView({
    block: "center",
    behavior: still ? "auto" : "smooth",
  });
  field.focus({ preventScroll: true });
}
