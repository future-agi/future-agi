import { newBackendRequest } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { expect, test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";

const UNKNOWN_CLUSTER_ID = "E-NONEXISTENT-LAZY-RCA-TRACE";

test(
  "FEED-E2E-002: lazy RCA trace endpoint fails closed for unauthenticated and missing clusters",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "FEED-E2E-002",
      area: "error-feed",
      userGoal:
        "The lazy Error Feed RCA trace endpoint rejects unauthenticated callers and fails closed for missing or unlicensed clusters",
      steps: [
        "request GET /tracer/feed/issues/<cluster_id>/rca-trace/ without credentials",
        "request GET /tracer/feed/issues/<cluster_id>/rca-trace/ as an authenticated actor for an unknown cluster",
      ],
      backendChecks: [
        "unauthenticated request returns 401 or 403",
        "authenticated request for a nonexistent cluster returns 402 (unlicensed) or 404 (not found), never 200 or 500",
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
      // Isolated E2E stacks without an Enterprise license fail closed with the
      // license gate's 402 (tfc/ee_gating.py FeatureUnavailable); licensed
      // stacks fail closed with 404 for an unknown cluster.
      expect([402, 404]).toContain(auth.status());
    } finally {
      await req.dispose();
    }
  },
);
