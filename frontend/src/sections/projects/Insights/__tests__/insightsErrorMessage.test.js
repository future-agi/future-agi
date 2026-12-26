import { describe, expect, it } from "vitest";
import { insightsErrorMessage } from "../insightsApi";

const FALLBACK = "Could not load Insights.";

describe("insightsErrorMessage 403 handling", () => {
  it("surfaces the server message for 403 no_workspace_access", () => {
    const serverMessage =
      "You do not have access to any workspace in this organization.";
    const result = insightsErrorMessage(
      {
        statusCode: 403,
        code: "no_workspace_access",
        message: serverMessage,
      },
      FALLBACK,
    );

    expect(result).toBe(serverMessage);
  });

  it("still surfaces the server message for 403 permission_denied", () => {
    const serverMessage = "Viewers cannot start an Insights report.";
    const result = insightsErrorMessage(
      {
        statusCode: 403,
        code: "permission_denied",
        message: serverMessage,
      },
      FALLBACK,
    );

    expect(result).toBe(serverMessage);
  });

  it("falls back to the generic message for an uncategorized 403", () => {
    const result = insightsErrorMessage(
      {
        statusCode: 403,
        message: "Internal policy detail that should not be shown.",
      },
      FALLBACK,
    );

    expect(result).toBe(FALLBACK);
  });

  it("falls back when a 403 no_workspace_access message is multiline or over 240 chars", () => {
    expect(
      insightsErrorMessage(
        {
          statusCode: 403,
          code: "no_workspace_access",
          message: "Line one\nLine two",
        },
        FALLBACK,
      ),
    ).toBe(FALLBACK);

    expect(
      insightsErrorMessage(
        {
          statusCode: 403,
          code: "no_workspace_access",
          message: "a".repeat(241),
        },
        FALLBACK,
      ),
    ).toBe(FALLBACK);
  });
});
