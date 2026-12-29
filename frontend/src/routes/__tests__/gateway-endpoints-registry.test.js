import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";

describe("gateway console endpoint keys", () => {
  const keys = endpoints.gateway;

  it("registers the called AI Gateway endpoint keys with their expected paths", () => {
    expect({
      managedCredits: keys.managedCredits,
      providerCredentialTest: keys.providerCredentialTest("cred-7"),
      providerCredentialRotate: keys.providerCredentialRotate("cred-7"),
    }).toEqual({
      managedCredits: "/agentcc/managed-credits/",
      providerCredentialTest: "/agentcc/provider-credentials/cred-7/test/",
      providerCredentialRotate: "/agentcc/provider-credentials/cred-7/rotate/",
    });
  });

  it("encodes path parameters", () => {
    expect(keys.providerCredentialTest("cred/1")).toBe(
      "/agentcc/provider-credentials/cred%2F1/test/",
    );
    expect(keys.providerCredentialRotate("cred/1")).toBe(
      "/agentcc/provider-credentials/cred%2F1/rotate/",
    );
  });

  it("refuses to build a URL without its path parameter", () => {
    expect(() => keys.providerCredentialTest(null)).toThrow(/id/);
    expect(() => keys.providerCredentialRotate(undefined)).toThrow(/id/);
  });
});
