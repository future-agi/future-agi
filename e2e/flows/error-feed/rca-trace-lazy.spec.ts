import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { expect, test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

const UNKNOWN_CLUSTER_ID = "E-NONEXISTENT-LAZY-RCA-TRACE";

test(
  "FEED-E2E-002: lazy RCA trace endpoint rejects unauthenticated callers and unlicensed organizations",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "FEED-E2E-002",
      area: "error-feed",
      userGoal:
        "The lazy Error Feed RCA trace endpoint rejects unauthenticated callers and refuses an unlicensed organization with the licence 402",
      steps: [
        "request GET /tracer/feed/issues/<cluster_id>/rca-trace/ without credentials",
        "request GET /tracer/feed/issues/<cluster_id>/rca-trace/ as an authenticated actor of an unlicensed organization",
      ],
      backendChecks: [
        "unauthenticated request returns 401 or 403",
        "authenticated request from an unlicensed organization returns 402 upgrade_required for feature error_feed, never 200 or 500",
      ],
    }),
  },
  async ({ actor }) => {
    const req = await newBackendRequest();
    const url = `${E2E.apiUrl}/tracer/feed/issues/${UNKNOWN_CLUSTER_ID}/rca-trace/`;

    try {
      const unauth = await req.get(url);
      expect([401, 403]).toContain(unauth.status());

      const auth = await req.get(url, {
        headers: {
          Authorization: `Bearer ${actor.tokens.access}`,
          "X-Organization-Id": actor.organizationId,
          "X-Workspace-Id": actor.workspaceId,
        },
      });
      // The default actor's organization has no error_feed entitlement, so
      // ErrorFeedLicenseRequired refuses before any cluster lookup with the
      // shared licence 402 (tfc/ee_gating.py FeatureUnavailable).
      expect(auth.status()).toBe(402);
      expect(await auth.json()).toMatchObject({
        upgrade_required: true,
        error: { detail: { feature: "error_feed" } },
      });
    } finally {
      await req.dispose();
    }
  },
);
