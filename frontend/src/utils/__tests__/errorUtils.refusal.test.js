// A refusal (FA declining on purpose) carries error: {type: "refusal", kind,
// code, cause, next}. The shared error helpers and the query toast show its
// cause and next step, never the caller's fallback or "[object Object]". Text
// that merely says "refused" is not a refusal and keeps the old behaviour.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";

import {
  getInlineActionErrorMessage,
  getInlineLoadErrorMessage,
  getRequestErrorMessage,
  getSafeActionErrorMessage,
  getThrottledMessage,
} from "../errorUtils";
import { handleError } from "../queryErrorHandler";
import { MIXED_RUNS_TOAST_KEY } from "../mixedRunsRefusal";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const CAUSE = "An API key with this name already exists.";
const NEXT = "Choose a different name for the key.";
const FALLBACK = "Could not create the key. Please retry.";

const envelope = (overrides = {}) => ({
  type: "refusal",
  kind: "input",
  code: "KEYS_NAME_TAKEN",
  cause: CAUSE,
  next: NEXT,
  ...overrides,
});

// The body a route returns: legacy fields unchanged, error is the object.
const refusalBody = (status, overrides) => ({
  status: false,
  type: "conflict_error",
  code: "conflict",
  detail: CAUSE,
  message: CAUSE,
  result: CAUSE,
  error: envelope(overrides),
  statusCode: status,
});

// An axios error and the app client's rejected body (data spread + statusCode).
const axiosShape = (status, body) => ({ response: { status, data: body } });
const clientShape = (status, body) => ({ ...body, statusCode: status });

const query = () => ({ queryHash: "q", queryKey: ["q"] });

beforeEach(() => vi.clearAllMocks());

describe("shared error helpers show a refusal's cause and next step", () => {
  it.each([
    ["axios error", axiosShape],
    ["app client error", clientShape],
  ])("getSafeActionErrorMessage (%s)", (_, shape) => {
    const error = shape(409, refusalBody(409));
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("shows the refusal on a status that would collapse to the fallback", () => {
    const error = axiosShape(403, refusalBody(403, { kind: "auth" }));
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("shows a refusal whose legacy fields hold no usable string", () => {
    const error = axiosShape(422, {
      status: false,
      error: envelope({ kind: "setup", code: "DATASET_IMPORT_EMPTY" }),
    });
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
    expect(getInlineActionErrorMessage(error, FALLBACK)).toBe(
      `${CAUSE} ${NEXT}`,
    );
    expect(getInlineLoadErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
    expect(getRequestErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("getRequestErrorMessage shows a 429 refusal without extra guidance", () => {
    const error = axiosShape(
      429,
      refusalBody(429, { kind: "limit", code: "GATEWAY_BUDGET_EXCEEDED" }),
    );
    expect(getRequestErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("getThrottledMessage shows a 429 refusal's cause and next step", () => {
    const error = axiosShape(429, {
      ...refusalBody(429, { kind: "limit", code: "EVALS_RATE_LIMITED" }),
      code: "throttled",
    });
    expect(getThrottledMessage(error)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("never renders an error object as text", () => {
    // An object error that is not a well-formed refusal.
    const error = axiosShape(400, {
      status: false,
      error: { type: "refusal", kind: "input" },
    });
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(FALLBACK);
    expect(getRequestErrorMessage(error, FALLBACK)).toBe(FALLBACK);
    expect(getRequestErrorMessage(error, FALLBACK)).not.toContain("[object");
  });

  it("keeps the old message when only the text says refused", () => {
    const text = "The provider refused the request: content policy.";
    const error = axiosShape(400, {
      status: false,
      code: "refused",
      message: text,
      error: text,
      result: text,
    });
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(text);
    expect(getRequestErrorMessage(error, FALLBACK)).toBe(text);
    const failure = axiosShape(500, { status: false, error: text });
    expect(getSafeActionErrorMessage(failure, FALLBACK)).toBe(FALLBACK);
  });
});

describe("query and mutation toasts for a refusal", () => {
  it("toasts the cause and next step in the info variant", () => {
    handleError(clientShape(409, refusalBody(409)), query());
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    const [message, options] = enqueueSnackbar.mock.calls[0];
    expect(message).toBe(`${CAUSE} ${NEXT}`);
    expect(options.variant).toBe("info");
  });

  it("toasts a refusal whose body has no result field", () => {
    handleError(
      clientShape(403, { status: false, error: envelope({ kind: "auth" }) }),
      query(),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      `${CAUSE} ${NEXT}`,
      expect.objectContaining({ variant: "info" }),
    );
  });

  it("keeps the mixed-runs toast key for a refusal on that read", () => {
    const words =
      "Runs require the same immutable version, trial plan and evaluator bindings; mixed comparison is not supported.";
    handleError(
      clientShape(409, {
        status: false,
        result: words,
        message: words,
        error: envelope({ kind: "policy", code: "EXPERIMENTS_RUNS_MIXED" }),
      }),
      query(),
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    const [message, options] = enqueueSnackbar.mock.calls[0];
    expect(message).toBe(`${CAUSE} ${NEXT}`);
    expect(options).toMatchObject({
      variant: "info",
      key: MIXED_RUNS_TOAST_KEY,
      preventDuplicate: true,
    });
  });

  it("does not toast a refusal its caller reports itself", () => {
    handleError(clientShape(409, refusalBody(409)), {
      options: { meta: { errorHandled: true } },
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("keeps the error toast when only the text says refused", () => {
    const text = "The provider refused the request: content policy.";
    handleError(
      clientShape(400, {
        status: false,
        code: "refused",
        result: text,
        error: text,
      }),
      query(),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(text, { variant: "error" });
  });
});

describe("a refusal envelope is trusted only on a 4xx response", () => {
  it.each([
    ["axios error", axiosShape],
    ["app client error", clientShape],
  ])("a 500 with type refusal is not shown as a refusal (%s)", (_, shape) => {
    const error = shape(500, refusalBody(500));
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(FALLBACK);
    expect(getInlineActionErrorMessage(error, FALLBACK)).toBe(FALLBACK);
  });

  it("toasts a 500 with type refusal as a failure, never the refusal", () => {
    handleError(clientShape(500, refusalBody(500)), query());
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith("Something went wrong", {
      variant: "error",
    });
  });
});

describe("a refusal's cause and next pass the safe-message checks", () => {
  const DEFAULT_CAUSE = "You already have an API key with this name.";
  const DEFAULT_NEXT =
    "Choose a different name for the new key, then create it again.";

  it.each([
    ["an internal marker", "Traceback (most recent call last): KeyError"],
    ["SQL text", "SELECT name FROM accounts_apikey WHERE org_id = 7"],
    ["text over the cap", "k".repeat(241)],
  ])("a cause with %s falls back in the helpers and the toast", (_, cause) => {
    const error = clientShape(409, refusalBody(409, { cause }));
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(
      `${DEFAULT_CAUSE} ${NEXT}`,
    );
    expect(getRequestErrorMessage(error, FALLBACK)).toBe(
      `${DEFAULT_CAUSE} ${NEXT}`,
    );
    handleError(error, query());
    expect(enqueueSnackbar).toHaveBeenCalledWith(`${DEFAULT_CAUSE} ${NEXT}`, {
      variant: "info",
      preventDuplicate: true,
    });
  });

  it("a next with an internal marker falls back on a 429", () => {
    const error = axiosShape(
      429,
      refusalBody(429, { kind: "limit", next: "elapsed 12 s, Code: 241" }),
    );
    expect(getThrottledMessage(error)).toBe(`${CAUSE} ${DEFAULT_NEXT}`);
  });

  it("a normal 4xx refusal still shows its cause and next unchanged", () => {
    const error = axiosShape(422, refusalBody(422));
    expect(getSafeActionErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
    expect(getRequestErrorMessage(error, FALLBACK)).toBe(`${CAUSE} ${NEXT}`);
  });
});
