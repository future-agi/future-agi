import { describe, expect, it } from "vitest";
import { validateContractedRequestConfig } from "../openapi-contract";

// #3654 review: the duplicate request's definition is a complete alert form,
// not a map of strings. Runtime request validation must accept it.
describe("monitor duplicate definition request contract", () => {
  it("accepts a full form definition with typed values", () => {
    const result = validateContractedRequestConfig({
      method: "post",
      url: "/tracer/user-alerts/duplicate/",
      data: {
        id: "00000000-0000-0000-0000-000000000001",
        name: "Copy",
        definition: {
          name: "Copy",
          project: "00000000-0000-0000-0000-000000000002",
          metric_type: "count_of_errors",
          critical_threshold_value: 5,
          alert_frequency: 60,
          notification_emails: ["oncall@example.test"],
          is_mute: false,
          filters: {},
        },
      },
    });
    expect(result.ok, JSON.stringify(result.error?.message ?? result)).toBe(
      true,
    );
  });
});
