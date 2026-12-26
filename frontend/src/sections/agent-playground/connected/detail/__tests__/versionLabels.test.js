import { describe, it, expect } from "vitest";
import {
  CHECK_WAIT_LIMIT_MS,
  FAILURE_TEXT,
  canRetry,
  failureText,
  missingCredentials,
  noCodeChangesLabel,
} from "../versionLabels";

describe("failureText for a model error", () => {
  const modelError = (extra) => ({
    code: "agent_reading_model_error",
    message: "",
    retryable: true,
    ...extra,
  });

  it("says the provider is busy for a busy failure", () => {
    expect(failureText(modelError({ providerFailure: "provider_busy" }))).toBe(
      "The model provider is busy right now. Try Retry read in a few minutes.",
    );
  });

  it("says the request was refused and names the key for a refused failure", () => {
    const text = failureText(
      modelError({ providerFailure: "provider_refused" }),
    );

    expect(text).toContain("refused the request");
    expect(text).toContain("check the model key");
  });

  it("explains that the gateway key is not allowed for a gateway denial", () => {
    const text = failureText(
      modelError({ providerFailure: "gateway_denied" }),
    );

    expect(text).toContain("gateway key is not allowed");
    expect(text).not.toContain("provider refused");
    expect(text).not.toContain("temporary limit");
    expect(text).not.toMatch(/\b(40\d|50\d)\b/);
  });

  it("keeps the generic text and points to Retry read when it can be retried", () => {
    expect(failureText(modelError({ providerFailure: null }))).toBe(
      "The model reading the agent returned an error. Try Retry read.",
    );
  });

  it("drops the Retry read sentence when the failure is not retryable", () => {
    expect(
      failureText(modelError({ providerFailure: null, retryable: false })),
    ).toBe("The model reading the agent returned an error.");
  });

  it("never shows a raw status code", () => {
    const text = failureText(modelError({ providerFailure: "provider_busy" }));

    expect(text).not.toMatch(/\b(40\d|50\d)\b/);
  });
});

describe("failureText", () => {
  it.each([
    "agent_reading_call_limit",
    "agent_reading_timed_out",
    "agent_reading_crashed",
    "agent_reading_invalid",
    "agent_reading_model_error",
    "agent_reading_incomplete",
    "agent_reading_too_large",
    "agent_document_invalid",
    "reading_source_empty",
    "reading_job_invalid",
    "reading_output_not_empty",
  ])("shows the page's own words for %s, not the reading's message", (code) => {
    const text = failureText({
      code,
      message: "RuntimeError: provider said 401 for key sk-live-123",
    });
    expect(text).toBe(
      code === "agent_reading_model_error"
        ? `${FAILURE_TEXT[code]} Try Retry read.`
        : FAILURE_TEXT[code],
    );
    expect(text).not.toMatch(/sk-live|RuntimeError/);
  });

  it("never tells a reader to try again, since Retry shows only when it can", () => {
    const readingCodes = Object.keys(FAILURE_TEXT).filter(
      (code) => code.startsWith("agent_") || code.startsWith("reading_"),
    );
    readingCodes
      .filter((code) => code !== "agent_reading_unavailable")
      .forEach((code) => expect(FAILURE_TEXT[code]).not.toMatch(/try again/i));
  });

  it("appends model call counts for agent_reading_call_limit when present", () => {
    expect(
      failureText({
        code: "agent_reading_call_limit",
        message: "Stopped.",
        calls: 61,
        limit: 60,
      }),
    ).toBe(`${FAILURE_TEXT.agent_reading_call_limit} (61/60 model calls)`);
  });

  it("falls back to the reading's message for a code it doesn't know", () => {
    expect(failureText({ code: "something_new", message: "It broke." })).toBe(
      "It broke.",
    );
    expect(failureText({ code: "something_new" })).toBe("something_new");
    expect(failureText(null)).toBe("");
  });
});

describe("canRetry", () => {
  const now = Date.parse("2026-11-18T12:00:00Z");
  const at = (ms) => new Date(now - ms).toISOString();

  it("offers Retry on a check pending past the server's wait limit", () => {
    expect(
      canRetry(
        { check: "pending", createdAt: at(CHECK_WAIT_LIMIT_MS + 1000) },
        now,
      ),
    ).toBe(true);
  });

  it("waits on a pending check restarted within the limit", () => {
    expect(
      canRetry(
        {
          check: "pending",
          createdAt: at(3 * CHECK_WAIT_LIMIT_MS),
          checkStartedAt: at(60 * 1000),
        },
        now,
      ),
    ).toBe(false);
    expect(canRetry({ check: "pending" }, now)).toBe(false);
  });

  it("offers Retry on a failed check unless the failure says it can't help", () => {
    expect(canRetry({ check: "failed", checkFailure: null }, now)).toBe(true);
    expect(
      canRetry({ check: "failed", checkFailure: { retryable: false } }, now),
    ).toBe(false);
    expect(
      canRetry(
        {
          check: "failed",
          checkFailure: { code: "credentials_missing", retryable: false },
        },
        now,
      ),
    ).toBe(false);
    expect(
      canRetry(
        {
          check: "failed",
          checkFailure: { code: "agent_type_unsupported", retryable: false },
        },
        now,
      ),
    ).toBe(false);
    expect(
      canRetry(
        {
          check: "failed",
          checkFailure: { code: "agent_reading_call_limit", retryable: false },
        },
        now,
      ),
    ).toBe(true);
    expect(
      canRetry(
        {
          check: "failed",
          checkFailure: { code: "agent_reading_timed_out", retryable: false },
        },
        now,
      ),
    ).toBe(true);
  });

  it.each(["reading_source_empty", "agent_document_invalid"])(
    "does not offer Retry for %s, since a second read fails the same way",
    (code) => {
      expect(
        canRetry(
          { check: "failed", checkFailure: { code, retryable: false } },
          now,
        ),
      ).toBe(false);
    },
  );

  it("offers Retry for a passed version only when its connector can be settled", () => {
    expect(canRetry({ check: "passed", canSettleConnector: true }, now)).toBe(
      true,
    );
    expect(canRetry({ check: "passed", canSettleConnector: false }, now)).toBe(
      false,
    );
    expect(canRetry({ check: "passed" }, now)).toBe(false);
  });
});

describe("missingCredentials", () => {
  it("names each credential a check found missing", () => {
    expect(
      missingCredentials({
        code: "credentials_missing",
        message: "Missing credentials: API_KEY, OTHER_TOKEN",
        missing: ["API_KEY", "OTHER_TOKEN"],
      }),
    ).toEqual(["API_KEY", "OTHER_TOKEN"]);
  });

  it("names none for any other failure", () => {
    expect(
      missingCredentials({ code: "agent_reading_crashed", message: "x, y" }),
    ).toEqual([]);
    expect(missingCredentials(null)).toEqual([]);
  });
});

describe("noCodeChangesLabel", () => {
  it("names the version the code matches", () => {
    expect(noCodeChangesLabel(1)).toBe("No code changes from v1");
    expect(noCodeChangesLabel(12)).toBe("No code changes from v12");
  });

  it("is empty when the version has no mark", () => {
    expect(noCodeChangesLabel(null)).toBeNull();
    expect(noCodeChangesLabel(undefined)).toBeNull();
    expect(noCodeChangesLabel("1")).toBeNull();
  });
});
