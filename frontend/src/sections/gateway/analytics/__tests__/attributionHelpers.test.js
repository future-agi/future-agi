import { describe, expect, it } from "vitest";

import {
  buildAttributionSummary,
  buildLogsDrilldownUrl,
  normalizeAttributionRows,
} from "../attributionHelpers";
import { buildFilterParams } from "../../logs/hooks/useRequestLogs";

describe("attributionHelpers & log drilldown", () => {
  it("normalizes per-user and per-API-key attribution rows", () => {
    const users = normalizeAttributionRows(
      [
        {
          user_id: "u-1",
          display_name: "Alice",
          email: "alice@example.com",
          request_count: 20,
          error_count: 2,
          total_cost: 1.5,
          total_tokens: 4000,
          avg_latency_ms: 120.4,
          last_seen: "2026-12-11T10:00:00Z",
        },
      ],
      "user_id",
    );
    expect(users[0]).toMatchObject({
      id: "u-1",
      label: "Alice",
      subtitle: "alice@example.com",
      requestCount: 20,
      errorCount: 2,
      errorRate: 0.1,
    });

    const summary = buildAttributionSummary({
      range: "24h",
      scope: "workspace",
      summary: {
        total_requests: 50,
        error_count: 5,
        unique_users: 3,
        unique_api_keys: 2,
      },
    });
    expect(summary.errorRate).toBe(0.1);
    expect(summary.uniqueUsers).toBe(3);
    expect(summary.uniqueApiKeys).toBe(2);
  });

  it("builds snake_case log drilldown URLs and request-log filter params", () => {
    const url = buildLogsDrilldownUrl({
      userId: "u-1",
      apiKeyId: "k-1",
      accountPoolId: "pool-9",
      isError: true,
    });
    expect(url).toBe(
      "/gateway/logs?user_id=u-1&api_key_id=k-1&account_pool_id=pool-9&is_error=true",
    );

    expect(
      buildFilterParams({
        userId: "u-1",
        apiKeyId: "k-1",
        accountPoolId: "pool-9",
      }),
    ).toEqual({
      user_id: "u-1",
      api_key_id: "k-1",
      account_pool_id: "pool-9",
    });
  });
});
