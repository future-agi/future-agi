import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";

describe("gateway console endpoint keys", () => {
  const keys = endpoints.gateway;

  it("registers the called AI Gateway endpoint keys with their expected paths", () => {
    expect({
      managedCredits: keys.managedCredits,
      managedCreditEntries: keys.managedCreditEntries,
      managedCreditStatement: keys.managedCreditStatement,
      managedCreditCheckout: keys.managedCreditCheckout,
      managedCreditCheckoutStatus: keys.managedCreditCheckoutStatus("cs_1"),
      managedCreditSettings: keys.managedCreditSettings,
      providerCredentialTest: keys.providerCredentialTest("cred-7"),
      providerCredentialRotate: keys.providerCredentialRotate("cred-7"),
    }).toEqual({
      managedCredits: "/agentcc/managed-credits/",
      managedCreditEntries: "/agentcc/managed-credits/entries/",
      managedCreditStatement: "/agentcc/managed-credits/statement/",
      managedCreditCheckout: "/agentcc/managed-credits/checkout/",
      managedCreditCheckoutStatus: "/agentcc/managed-credits/checkout/cs_1/",
      managedCreditSettings: "/agentcc/managed-credits/settings/",
      providerCredentialTest: "/agentcc/provider-credentials/cred-7/test/",
      providerCredentialRotate: "/agentcc/provider-credentials/cred-7/rotate/",
    });
  });

  it("encodes path parameters", () => {
    expect(keys.managedCreditCheckoutStatus("cs/1")).toBe(
      "/agentcc/managed-credits/checkout/cs%2F1/",
    );
    expect(keys.providerCredentialTest("cred/1")).toBe(
      "/agentcc/provider-credentials/cred%2F1/test/",
    );
  });

  it("refuses to build a URL without its path parameter", () => {
    expect(() => keys.managedCreditCheckoutStatus(undefined)).toThrow(
      /session_id/,
    );
    expect(() => keys.providerCredentialTest(null)).toThrow(/id/);
  });
});
