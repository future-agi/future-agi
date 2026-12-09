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

// Input ids a build form gives the fields preflight can send the user back to.
export const PREFLIGHT_FIELD = {
  key: "preflight-field-key",
  agent: "preflight-field-agent",
  repo: "preflight-field-repo",
};

const FIELD_OF_CHECK = {
  credentials_present: PREFLIGHT_FIELD.key,
  credentials_valid: PREFLIGHT_FIELD.key,
  connected_agent_keys: PREFLIGHT_FIELD.key,
  provider_target: PREFLIGHT_FIELD.agent,
  source: PREFLIGHT_FIELD.repo,
};

// The id of the field that fixes the check, or null. The form may not have it.
export const fieldOfCheck = (check) =>
  (check && FIELD_OF_CHECK[check.id]) || null;

// The failed check a live probe row reports: the server joins failed probe messages into its detail.
export const checkOfProbe = (result, probe) =>
  (result?.checks || []).find(
    (check) =>
      check.status === "failed" &&
      CREDENTIAL_CHECKS.has(check.id) &&
      !!probe.message &&
      String(check.detail || "").includes(probe.message),
  ) || null;

// The first failed check a field can fix.
export const firstFixable = (result) =>
  (result?.checks || []).find(
    (check) => check.status === "failed" && fieldOfCheck(check),
  ) || null;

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
