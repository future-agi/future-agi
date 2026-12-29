import { describe, expect, it } from "vitest";
import {
  GATEWAY_AUTHENTICATION_REMEDY,
  getGatewayAuthenticationErrorMessage,
  getInlineLoadErrorMessage,
  getThrottledMessage,
} from "../errorUtils";

describe("errorUtils gateway, throttled, and inline load helpers", () => {
  it("returns fixed remedy for 401 gateway_request_rejected and hides upstream text", () => {
    expect(
      getGatewayAuthenticationErrorMessage({
        response: {
          status: 401,
          data: {
            code: "gateway_request_rejected",
            message: "upstream sk-secret detail",
          },
        },
      }),
    ).toBe(GATEWAY_AUTHENTICATION_REMEDY);

    expect(
      getGatewayAuthenticationErrorMessage({
        response: { status: 401, data: { code: "token_expired" } },
      }),
    ).toBeNull();
  });

  it("returns safe throttled messages and falls back on internal/SQL errors", () => {
    expect(
      getThrottledMessage({
        response: {
          status: 429,
          data: { code: "throttled", message: "Too many filter requests." },
        },
      }),
    ).toBe("Too many filter requests.");

    expect(
      getThrottledMessage({
        response: {
          status: 429,
          data: { code: "throttled", message: "SELECT * FROM secrets" },
        },
      }),
    ).toContain("Rate limit reached.");

    expect(
      getThrottledMessage({
        response: { status: 500, data: { code: "internal_error" } },
      }),
    ).toBeNull();
  });

  it("delegates inline load errors safely with fallback", () => {
    expect(
      getInlineLoadErrorMessage(
        { response: { status: 500, data: { message: "Traceback: fail" } } },
        "Failed to load folders",
      ),
    ).toBe("Failed to load folders");
  });
});
