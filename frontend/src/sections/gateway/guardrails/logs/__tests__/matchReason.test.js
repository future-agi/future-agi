import { describe, expect, it } from "vitest";

import {
  displayAction,
  matchReason,
  reasonText,
} from "../TriggeredRequestsTab";

// A row with no error message (a block recorded with its checks) reads its
// Why from guardrail_results, where the gateway keeps each check's reason.
describe("Triggered requests Why", () => {
  it("reads the reason from guardrail_results when there is no error message", () => {
    expect(
      matchReason({
        status_code: 200,
        guardrail_results: {
          action: "block",
          checks: [
            { name: "pii", action: "block", message: "Email address found" },
            { name: "toxicity", action: "pass" },
          ],
        },
      }),
    ).toBe("Email address found");
  });

  it("reads guardrail_results stored as a JSON string, with details as the message", () => {
    expect(
      matchReason({
        guardrail_results: JSON.stringify([
          { name: "leak", action: "block", details: "Key-like string" },
        ]),
      }),
    ).toBe("Key-like string");
  });

  it("keeps the block message first when there is one", () => {
    expect(
      matchReason({
        error_message: "Request blocked by guardrail: pii — Email found",
        guardrail_results: { checks: [{ action: "block", message: "x" }] },
      }),
    ).toBe("Email found");
  });

  // The rows of GET request-logs/ for requests a key policy redacted.
  const REDACTED = [
    {
      mode: "enforce",
      name: "keyword-blocklist",
      score: 1,
      action: "redact",
      message: "Redacted blocklist matches (2 found)",
      outcome: "redacted",
      policy_id: "b038320c-2b6d-4c7f-a4df-eae5c6aec4f4",
      threshold: 0.8,
      policy_name: "c0-redact",
      policy_scope: "key",
    },
  ];

  it.each([
    [200, ""],
    [404, "no route /v1/responses"],
  ])(
    "says why a request was redacted, not why it failed afterwards (%s)",
    (status, error) => {
      expect(
        matchReason({
          status_code: status,
          error_message: error,
          metadata: {
            guardrail_action: "redacted",
            guardrail_name: "keyword-blocklist",
          },
          guardrail_results: REDACTED,
        }),
      ).toBe("Redacted blocklist matches (2 found)");
    },
  );

  it("does not give a later failure as the reason of a warned or logged request", () => {
    const failed = {
      status_code: 404,
      error_message: "no route /v1/responses",
    };
    expect(
      matchReason({
        ...failed,
        metadata: {
          guardrail_action: "warned",
          guardrail_warnings: "pii-detection: Email address found",
        },
      }),
    ).toBe("Email address found");
    // Stored by an earlier gateway: a check that masked was recorded as logged.
    expect(
      matchReason({
        ...failed,
        metadata: { guardrail_action: "logged" },
        guardrail_results: [
          { name: "pii-detection", action: "mask", message: "Masked 1 email" },
        ],
      }),
    ).toBe("Masked 1 email");
    expect(
      matchReason({
        ...failed,
        metadata: { guardrail_action: "logged" },
        guardrail_results: null,
      }),
    ).toBe("");
  });

  it("keeps the failure of a request whose action nobody recorded", () => {
    expect(
      matchReason({ error_message: "no route", guardrail_results: null }),
    ).toBe("no route");
  });

  it("reads a redaction from the check's outcome, not from its action alone", () => {
    expect(displayAction("", REDACTED)).toBe("redacted");
    expect(displayAction("", [{ ...REDACTED[0], outcome: "logged" }])).not.toBe(
      "redacted",
    );
  });

  // As v1.68.0 stored an organization's checks (guardrails/plugin.go
  // recordOrgOutcome, applyMetadata): the request is "logged" or "warned",
  // the check that rewrote the text has the outcome "redacted".
  const EARLIER = {
    name: "pii-detection",
    score: 1,
    threshold: 0.8,
    action: "mask",
    message: "Masked 1 email",
    policy_name: "Organization guardrails",
    policy_scope: "org",
    mode: "enforce",
    outcome: "redacted",
  };

  it.each(["logged", "warned"])(
    "reads an earlier redaction recorded as %s as redacted",
    (recorded) => {
      expect(displayAction(recorded, [EARLIER])).toBe("redacted");
      expect(displayAction("blocked", [EARLIER])).toBe("blocked");
      expect(displayAction(recorded, [{ ...EARLIER, outcome: "logged" }])).toBe(
        recorded,
      );
      expect(
        matchReason({
          status_code: 404,
          error_message: "no route /v1/responses",
          metadata: { guardrail_action: recorded },
          guardrail_results: [EARLIER],
        }),
      ).toBe("Masked 1 email");
    },
  );

  it("says what a check set to log redacted beside another check's warning", () => {
    expect(
      matchReason({
        status_code: 200,
        metadata: {
          guardrail_action: "warned",
          guardrail_warnings: "topic-restriction: Off topic",
        },
        guardrail_results: [
          { ...EARLIER, action: "log" },
          {
            ...EARLIER,
            name: "topic-restriction",
            action: "warn",
            message: "Off topic",
            outcome: "warned",
          },
        ],
      }),
    ).toBe("Masked 1 email; Off topic");
  });

  it("is empty when nothing says why, and the cell reads the empty mark", () => {
    expect(matchReason({ guardrail_results: "not json" })).toBe("");
    expect(reasonText("")).toBe("—");
    expect(reasonText("Email found")).toBe("Email found");
  });
});
