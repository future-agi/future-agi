// Request bodies for the passkey endpoints, shaped as the API contract
// declares them (checked in development builds and by
// auth/__tests__/passkey-requests.test.js).
// - The options endpoints take an empty JSON object, not a missing body.
// - `credential` is the browser's response object. The backend (webauthn 2.5)
//   also accepts it as a JSON string, which is what these screens used to send.

// For endpoints whose contract is an empty object (passkey options, TOTP
// setup): development builds reject a missing body.
export const emptyRequestBody = () => ({});

export const passkeyOptionsBody = emptyRequestBody;

export const passkeyCredentialBody = (credential, extra = {}) => ({
  ...extra,
  credential,
});
