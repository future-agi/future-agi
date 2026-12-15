import { deriveAppReadiness, deriveMethodReadiness } from "./catalog-model";

// One coordinated deployment switch; only an explicit false rolls it back.
export function readinessCutoverEnabled() {
  return import.meta.env.VITE_CONNECTORS_READINESS_CUTOVER !== "false";
}

export function catalogSignInReleased(status) {
  return (
    !status?.isError &&
    !status?.isPending &&
    !status?.isLoading &&
    status?.data?.features?.upstream_oauth === true &&
    status?.data?.features?.connector_oauth_callback_v2 === true
  );
}

export function catalogReadiness(
  app,
  { cutover = readinessCutoverEnabled(), ...inputs } = {},
) {
  // Rollback retains saved facts, authorized starts and known blockers. It
  // suppresses positive applied/live proof instead of reviving inventory as
  // readiness. All surfaces still receive the same method decisions.
  return deriveAppReadiness(app, { ...inputs, readinessReleased: cutover });
}

// Your accounts also includes servers with no catalog app. A current own
// row can still report independent custody, but cannot prove gateway use.
export function accountReadiness(row, { current, switchState, matched }) {
  if (matched?.method === "personal_oauth") return matched;
  return deriveMethodReadiness({
    server: { server_id: row.server_id, credential_mode: "per_user" },
    account: row,
    accountCurrent: current,
    switchState,
  });
}
