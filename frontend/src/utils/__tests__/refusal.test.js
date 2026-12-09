import { describe, expect, it } from "vitest";

import {
  GENERIC_REFUSAL_CAUSE,
  GENERIC_REFUSAL_NEXT,
  REFUSAL_DEFAULTS,
  isRefusal,
  parseRefusal,
  refusalMessage,
  vetRefusal,
} from "../refusal";

const envelope = {
  type: "refusal",
  kind: "input",
  code: "KEYS_NAME_TAKEN",
  cause: "An API key with this name already exists.",
  next: "Choose a different name for the key.",
};

// The app client's rejected body: the interceptor sets statusCode from the
// response. A refusal is read on a 4xx only.
const clientError = (error, statusCode = 409) => ({ statusCode, error });

describe("parseRefusal", () => {
  it("reads the envelope from an axios error response", () => {
    const error = {
      response: {
        status: 409,
        data: { status: false, message: envelope.cause, error: envelope },
      },
    };
    expect(parseRefusal(error)).toEqual({
      kind: "input",
      code: "KEYS_NAME_TAKEN",
      cause: envelope.cause,
      next: envelope.next,
    });
  });

  it("reads the envelope from the shared client's rejected body", () => {
    const error = {
      status: false,
      statusCode: 429,
      message: "Budget exhausted",
      error: {
        ...envelope,
        kind: "limit",
        code: "GATEWAY_BUDGET_EXHAUSTED",
        retryable: true,
        docs: "docs/public-docs/refusals.md",
      },
    };
    const refusal = parseRefusal(error);
    expect(refusal.code).toBe("GATEWAY_BUDGET_EXHAUSTED");
    expect(refusal.kind).toBe("limit");
    expect(refusal.retryable).toBe(true);
    expect(refusal.docs).toBe("docs/public-docs/refusals.md");
  });

  it("is null for an error whose text says refused", () => {
    const failure = {
      statusCode: 502,
      message: "The provider refused the request (refused).",
      error: "The provider refused the request (refused).",
      result: "refused",
    };
    expect(parseRefusal(failure)).toBeNull();
    expect(isRefusal(failure)).toBe(false);
    expect(
      parseRefusal({ response: { data: { error: { type: "error" } } } }),
    ).toBeNull();
  });

  it("is null for a malformed envelope", () => {
    for (const broken of [
      { ...envelope, kind: "crash" },
      { ...envelope, code: "lower_case" },
      { ...envelope, cause: " " },
      { ...envelope, next: undefined },
    ]) {
      expect(parseRefusal(clientError(broken))).toBeNull();
    }
    expect(parseRefusal(null)).toBeNull();
    expect(parseRefusal("refused")).toBeNull();
  });

  it("drops a docs value that is not a public docs page", () => {
    for (const docs of [
      ["javascript", "alert(1)"].join(":"),
      "https://evil.test/x",
      "docs/public-docs/../internal/x.md",
      "docs/internal/x.md",
    ]) {
      expect(
        parseRefusal(clientError({ ...envelope, docs })),
      ).not.toHaveProperty("docs");
    }
    expect(
      parseRefusal(
        clientError({ ...envelope, docs: "docs/public-docs/a/b.md#x" }),
      ).docs,
    ).toBe("docs/public-docs/a/b.md#x");
  });

  it("words a refusal as its cause then its next step", () => {
    expect(refusalMessage(parseRefusal(clientError(envelope)))).toBe(
      "An API key with this name already exists. Choose a different name for the key.",
    );
    expect(refusalMessage(null)).toBe("");
  });
});

describe("parseRefusal reads an envelope only on a 4xx response", () => {
  it.each([400, 403, 409, 410, 422, 429, 499])("reads it on %i", (status) => {
    expect(
      parseRefusal({ response: { status, data: { error: envelope } } }),
    ).toEqual({
      kind: "input",
      code: "KEYS_NAME_TAKEN",
      cause: envelope.cause,
      next: envelope.next,
    });
    expect(parseRefusal(clientError(envelope, status))?.cause).toBe(
      envelope.cause,
    );
  });

  it.each([500, 502, 503, 200, 302, 399, 500.5])(
    "is null on %s, so the body takes the normal error path",
    (status) => {
      expect(
        parseRefusal({ response: { status, data: { error: envelope } } }),
      ).toBeNull();
      expect(parseRefusal(clientError(envelope, status))).toBeNull();
      expect(isRefusal(clientError(envelope, status))).toBe(false);
    },
  );

  it("reads SANDBOX_NOT_READY on a 503 as a retryable refusal", () => {
    const sandbox = {
      ...envelope,
      kind: "setup",
      code: "SANDBOX_NOT_READY",
      retryable: false,
    };
    const fromClient = parseRefusal(clientError(sandbox, 503));
    expect(fromClient).toMatchObject({
      code: "SANDBOX_NOT_READY",
      kind: "setup",
      retryable: true,
    });
    expect(
      parseRefusal({ response: { status: 503, data: { error: sandbox } } }),
    ).toMatchObject({ code: "SANDBOX_NOT_READY", retryable: true });
    // Only this refusal is read on a 503.
    expect(parseRefusal(clientError(sandbox, 500))).toBeNull();
  });

  it("is null without a status", () => {
    expect(parseRefusal({ error: envelope })).toBeNull();
    expect(
      parseRefusal({ response: { data: { error: envelope } } }),
    ).toBeNull();
  });

  it("takes the response status over a status in the body", () => {
    expect(
      parseRefusal({ statusCode: 500, status: 409, error: envelope }),
    ).toBeNull();
    expect(
      parseRefusal({
        response: {
          status: 500,
          data: { statusCode: 409, status: 409, error: envelope },
        },
      }),
    ).toBeNull();
  });
});

describe("parseRefusal shows a cause and next only when they pass the safe-message checks", () => {
  const defaults = REFUSAL_DEFAULTS.KEYS_NAME_TAKEN;
  const parsed = (overrides, status = 409) =>
    parseRefusal(clientError({ ...envelope, ...overrides }, status));

  it("keeps a normal 4xx refusal's cause and next unchanged", () => {
    expect(parsed({})).toMatchObject({
      cause: envelope.cause,
      next: envelope.next,
    });
  });

  it.each([
    ["an internal error marker", "Traceback (most recent call last): boom."],
    ["a ClickHouse error", "DB::Exception: ClickHouse Code: 60 table missing."],
    ["query text", "Refused: SELECT id FROM accounts_user WHERE 1=1."],
    ["a lower-case select *", "Refused: select * from keys."],
    ["a line break", "This key name is taken.\nat views.py line 61"],
    ["a carriage return", "This key name is taken.\rsecond line"],
    ["more than 240 characters", `${"a".repeat(240)}b`],
  ])("replaces a cause with %s by the code's fixed sentence", (_, cause) => {
    const refusal = parsed({ cause });
    expect(refusal.cause).toBe(defaults.cause);
    expect(refusal.next).toBe(envelope.next);
  });

  it.each([
    ["an internal error marker", "Stack trace: at handler (x.js:1)."],
    ["query text", "Run SELECT * FROM keys to see the name."],
    ["a line break", "Pick another name.\nTraceback"],
    ["more than 240 characters", "n".repeat(241)],
  ])("replaces a next with %s by the code's fixed sentence", (_, next) => {
    const refusal = parsed({ next });
    expect(refusal.cause).toBe(envelope.cause);
    expect(refusal.next).toBe(defaults.next);
  });

  it("keeps a cause of exactly 240 characters", () => {
    const cause = "c".repeat(240);
    expect(parsed({ cause }).cause).toBe(cause);
  });

  it("keeps prose that says select in lower case", () => {
    const cause = "Please select a different name for the key.";
    expect(parsed({ cause }).cause).toBe(cause);
  });

  it("falls back to the generic sentences for a code without its own", () => {
    const refusal = parsed({
      code: "SOMETHING_NEW",
      cause: "Traceback (most recent call last)",
      next: "SELECT 1",
    });
    expect(refusal).toMatchObject({
      code: "SOMETHING_NEW",
      cause: GENERIC_REFUSAL_CAUSE,
      next: GENERIC_REFUSAL_NEXT,
    });
  });

  it("words the message from the vetted fields only", () => {
    expect(refusalMessage(parsed({ cause: "DB::Exception: boom" }))).toBe(
      `${defaults.cause} ${envelope.next}`,
    );
  });

  it("every fixed sentence passes the same checks", () => {
    for (const [code, sentences] of Object.entries(REFUSAL_DEFAULTS)) {
      expect(vetRefusal({ code, ...sentences })).toMatchObject(sentences);
    }
    expect(
      vetRefusal({
        code: "X_Y",
        cause: GENERIC_REFUSAL_CAUSE,
        next: GENERIC_REFUSAL_NEXT,
      }),
    ).toMatchObject({
      cause: GENERIC_REFUSAL_CAUSE,
      next: GENERIC_REFUSAL_NEXT,
    });
  });
});
