// The API of the release before this one refused a live session at the Omega
// session exchange with 401 and this code, when its last password or passkey
// check was old or missing. During a rollout this app can still meet that API.
// Such a refusal must not end the session, and another try soon after is right.
//
// For one release only: remove this file and its three uses once no
// environment runs an API that sends the code.
export const OLD_API_REAUTH_CODE = "omega_reauthentication_required";
