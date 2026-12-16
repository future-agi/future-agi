import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";

describe("gateway console endpoint keys", () => {
  const keys = endpoints.gateway;

  it("registers all 30 ported gateway endpoints with their Django URLs", () => {
    expect({
      managedCredits: keys.managedCredits,
      managedCreditEntries: keys.managedCreditEntries,
      managedCreditStatement: keys.managedCreditStatement,
      managedCreditCheckout: keys.managedCreditCheckout,
      managedCreditCheckoutStatus: keys.managedCreditCheckoutStatus("cs_1"),
      managedCreditSettings: keys.managedCreditSettings,
      managedCreditGrant: keys.managedCreditGrant,
      managedCreditAdjust: keys.managedCreditAdjust,
      managedCreditRefund: keys.managedCreditRefund,
      managedCreditReconciliation: keys.managedCreditReconciliation,
      managedCatalogEndpoints: keys.managedCatalogEndpoints,
      managedCatalogAccess: keys.managedCatalogAccess,
      managedCatalogStats: keys.managedCatalogStats,
      managedCatalogHistory: keys.managedCatalogHistory,
      managedCatalogRefresh: keys.managedCatalogRefresh,
      managedCatalogReplay: keys.managedCatalogReplay,
      capabilities: keys.capabilities,
      policyRollout: keys.policyRollout,
      policyRolloutStage: keys.policyRolloutStage,
      policyRolloutPromote: keys.policyRolloutPromote,
      policyRolloutAbort: keys.policyRolloutAbort,
      analyticsBillingSummary: keys.analyticsBillingSummary,
      analyticsBillingMargin: keys.analyticsBillingMargin,
      analyticsAgents: keys.analyticsAgents,
      analyticsFailures: keys.analyticsFailures,
      analyticsHealthSeries: keys.analyticsHealthSeries,
      analyticsReport: keys.analyticsReport,
      runs: keys.runs,
      runDetail: keys.runDetail("run-42"),
      providerCredentialTest: keys.providerCredentialTest("cred-7"),
      providerCredentialRotate: keys.providerCredentialRotate("cred-7"),
    }).toEqual({
      managedCredits: "/agentcc/managed-credits/",
      managedCreditEntries: "/agentcc/managed-credits/entries/",
      managedCreditStatement: "/agentcc/managed-credits/statement/",
      managedCreditCheckout: "/agentcc/managed-credits/checkout/",
      managedCreditCheckoutStatus: "/agentcc/managed-credits/checkout/cs_1/",
      managedCreditSettings: "/agentcc/managed-credits/settings/",
      managedCreditGrant: "/agentcc/managed-credits/grant/",
      managedCreditAdjust: "/agentcc/managed-credits/adjust/",
      managedCreditRefund: "/agentcc/managed-credits/refund/",
      managedCreditReconciliation: "/agentcc/managed-credits/reconciliation/",
      managedCatalogEndpoints: "/agentcc/managed-models/catalog/endpoints/",
      managedCatalogAccess: "/agentcc/managed-models/catalog/access/",
      managedCatalogStats: "/agentcc/managed-models/catalog/stats/",
      managedCatalogHistory: "/agentcc/managed-models/catalog/history/",
      managedCatalogRefresh: "/agentcc/managed-models/catalog/refresh/",
      managedCatalogReplay: "/agentcc/managed-models/catalog/replay/",
      capabilities: "/agentcc/capabilities/",
      policyRollout: "/agentcc/policy-rollout/",
      policyRolloutStage: "/agentcc/policy-rollout/stage/",
      policyRolloutPromote: "/agentcc/policy-rollout/promote/",
      policyRolloutAbort: "/agentcc/policy-rollout/abort/",
      analyticsBillingSummary: "/agentcc/analytics/billing-summary/",
      analyticsBillingMargin: "/agentcc/analytics/billing-margin/",
      analyticsAgents: "/agentcc/analytics/agents/",
      analyticsFailures: "/agentcc/analytics/failures/",
      analyticsHealthSeries: "/agentcc/analytics/health-series/",
      analyticsReport: "/agentcc/analytics/report/",
      runs: "/agentcc/runs/",
      runDetail: "/agentcc/runs/run-42/",
      providerCredentialTest: "/agentcc/provider-credentials/cred-7/test/",
      providerCredentialRotate: "/agentcc/provider-credentials/cred-7/rotate/",
    });
  });

  it("encodes path parameters", () => {
    expect(keys.runDetail("team/run 1")).toBe("/agentcc/runs/team%2Frun%201/");
    expect(keys.managedCreditCheckoutStatus("cs/1")).toBe(
      "/agentcc/managed-credits/checkout/cs%2F1/",
    );
    expect(keys.providerCredentialTest("cred/1")).toBe(
      "/agentcc/provider-credentials/cred%2F1/test/",
    );
  });

  it("refuses to build a URL without its path parameter", () => {
    expect(() => keys.runDetail("")).toThrow(/run_id/);
    expect(() => keys.managedCreditCheckoutStatus(undefined)).toThrow(
      /session_id/,
    );
    expect(() => keys.providerCredentialTest(null)).toThrow(/id/);
  });
});
