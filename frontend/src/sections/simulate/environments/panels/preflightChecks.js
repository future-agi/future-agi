// Server checks the credential rows already explain once one of them shows a failure.
const CREDENTIAL_CHECKS = new Set([
  "credentials_present",
  "credential_files",
  "credentials_valid",
]);

// The checks preflight failed that the credential report doesn't already show.
export const failedServerChecks = (result, credentialFailed) =>
  (result?.checks || []).filter(
    (check) =>
      check.status === "failed" &&
      !(credentialFailed && CREDENTIAL_CHECKS.has(check.id)),
  );
