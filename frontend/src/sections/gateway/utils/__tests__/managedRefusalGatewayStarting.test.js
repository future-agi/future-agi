import { describe, expect, it } from "vitest";

import {
  classify,
  readManagedFailure,
  readManagedRefusal,
} from "../managedRefusals";

const UNTRUSTED = "internal startup trace; key_123";

describe("gateway starting refusal row", () => {
  it("maps 503 gateway_starting with Retry-After guidance", () => {
    const result = {
      status_code: 503,
      guardrail_headers: { "Retry-After": "5" },
      body: {
        error: {
          code: "gateway_starting",
          type: "server_error",
          message: UNTRUSTED,
        },
      },
    };
    const mapped = readManagedRefusal(result);

    expect(mapped).toMatchObject({
      category: "other",
      title: "Gateway is starting",
      action: { label: "Try again after waiting" },
    });
    expect(mapped.body).toContain("Retry-After: 5.");
    expect(mapped.body).toContain("Wait before trying again.");
    expect(mapped.body).toContain("loading API keys");
    expect(mapped.body).toContain("not retry automatically");
    expect(mapped.body).not.toContain(UNTRUSTED);

    expect(
      readManagedFailure({
        response: {
          status: 503,
          data: result.body,
          headers: result.guardrail_headers,
        },
      }),
    ).toEqual(mapped);
  });

  it("asks to wait, not for an administrator, while a budget's spend is still read", () => {
    const mapped = classify(503, "budget_state_unavailable", {
      reason: "spend_not_read",
      remedy_hint: "retry",
    });
    expect(mapped.title).toBe("Budget state is unavailable");
    expect(mapped.action).toEqual({ label: "Try again once after waiting" });
  });

  it("omits Retry-After when header is absent or malformed", () => {
    for (const retryAfter of [undefined, null, "", "not-a-number", "-1"]) {
      const mapped = classify(503, "gateway_starting", {
        retryAfter,
        message: UNTRUSTED,
      });
      expect(mapped.title).toBe("Gateway is starting");
      expect(mapped.action).toEqual({ label: "Try again after waiting" });
      expect(mapped.body).not.toContain("Retry-After");
      expect(mapped.body).toContain("Wait before trying again.");
      expect(mapped.body).not.toContain(UNTRUSTED);
    }
  });

  it("fails closed when gateway_starting arrives on a non-503 status", () => {
    for (const status of [401, 500, 502]) {
      expect(
        classify(status, "gateway_starting", {
          retryAfter: "5",
          message: UNTRUSTED,
        }),
      ).toEqual({
        category: "other",
        title: "Request failed",
        body: "The gateway refused the request. The console will not retry automatically.",
        action: null,
      });
    }
  });
});
