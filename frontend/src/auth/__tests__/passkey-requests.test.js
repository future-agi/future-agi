import { beforeAll, describe, expect, it } from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  emptyRequestBody,
  passkeyCredentialBody,
  passkeyOptionsBody,
} from "../passkey-requests";

// A browser passkey response, shaped like @simplewebauthn/browser's output.
const credential = {
  id: "cred-id",
  rawId: "cred-id",
  type: "public-key",
  response: { clientDataJSON: "a", authenticatorData: "b", signature: "c" },
  clientExtensionResults: {},
};
const challengeToken = "3fa85f64-5717-4562-b3fc-2c963f66afa6";

const check = (url, data) =>
  validateContractedRequestConfig({ method: "post", url, data });

beforeAll(async () => {
  await loadOpenApiContract();
});

// Development builds block requests that don't match the API contract, which
// made passkey log in fail locally with a generic "Passkey sign-in failed.".
describe("passkey request bodies match the API contract", () => {
  it.each([
    ["/accounts/passkey/authenticate/options/", passkeyOptionsBody()],
    ["/accounts/passkey/register/options/", passkeyOptionsBody()],
    ["/accounts/2fa/totp/setup/", emptyRequestBody()],
    [
      "/accounts/passkey/authenticate/verify/",
      passkeyCredentialBody(credential, { session_id: "s" }),
    ],
    [
      "/accounts/2fa/verify/passkey/",
      passkeyCredentialBody(credential, {
        challenge_token: challengeToken,
        session_id: "s",
      }),
    ],
    [
      "/accounts/passkey/register/verify/",
      passkeyCredentialBody(credential, { name: "Laptop" }),
    ],
  ])("POST %s", (url, body) => {
    const result = check(url, body);
    expect(result.skipped).not.toBe(true);
    expect(result.ok).toBe(true);
  });

  it("rejects the shapes these screens used to send", () => {
    expect(check("/accounts/2fa/totp/setup/", undefined).ok).toBe(false);
    expect(check("/accounts/passkey/authenticate/options/", undefined).ok).toBe(
      false,
    );
    expect(
      check("/accounts/passkey/authenticate/verify/", {
        credential: JSON.stringify(credential),
        session_id: "s",
      }).ok,
    ).toBe(false);
  });
});
