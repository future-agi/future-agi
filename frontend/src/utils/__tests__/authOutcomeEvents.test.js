import { describe, expect, it } from "vitest";
import { loginFailure, signupFailure } from "../authOutcomeEvents";

describe("auth failure reasons", () => {
  it.each([
    ["LOGIN_ACCOUNT_BLOCKED", "account_blocked"],
    ["LOGIN_RECAPTCHA_FAILED", "recaptcha_failed"],
    ["LOGIN_TOO_MANY_ATTEMPTS", "too_many_attempts"],
    ["LOGIN_INVALID_CREDENTIALS", "invalid_credentials"],
    ["LOGIN_ACCOUNT_DEACTIVATED", "account_deactivated"],
    ["LOGIN_UNEXPECTED_ERROR", "unexpected_error"],
    ["LOGIN_IP_BLOCKED", "ip_blocked"],
    ["LOGIN_IP_RATE_LIMITED", "ip_rate_limited"],
    ["LOGIN_SERVICE_UNAVAILABLE", "service_unavailable"],
  ])("maps %s in an interceptor rejection", (code, reason) => {
    expect(loginFailure({ result: { error_code: code }, statusCode: 403 })).toEqual({
      reason_code: reason,
      status_code: 403,
    });
  });

  it.each([
    ["SIGNUP_VALIDATION_FAILED", "validation_failed"],
    ["SIGNUP_DOMAIN_RATE_LIMITED", "domain_rate_limited"],
    ["SIGNUP_IP_RATE_LIMITED", "ip_rate_limited"],
  ])("maps %s from a signup response", (code, reason) => {
    const data = { code, message: "private backend message" };
    expect(signupFailure({ response: { data, status: 400 } })).toEqual({
      reason_code: reason,
      status_code: 400,
    });
  });

  it.each([
    { result: "reCAPTCHA verification failed" },
    { code: "invalid", result: "reCAPTCHA verification failed" },
    { message: "private backend message" },
  ])("does not classify signup refusals by their message", (body) => {
    expect(signupFailure({ ...body, statusCode: 400 })).toEqual({
      reason_code: "unknown",
      status_code: 400,
    });
  });

  it.each([
    ["login", loginFailure],
    ["signup", signupFailure],
  ])("separates %s network failures from unknown errors", (_, classify) => {
    for (const error of [{ request: {} }, { transportCode: "ETIMEDOUT" }, { code: "ERR_NETWORK" }]) {
      expect(classify(error)).toEqual({ reason_code: "network_error", status_code: 0 });
    }
    expect(classify(new Error("private client error"))).toEqual({ reason_code: "unknown", status_code: 0 });
    const data = { error_code: "UNDECLARED_CODE", message: "private backend message" };
    expect(classify({ response: { data, status: 403 } })).toEqual({ reason_code: "unknown", status_code: 403 });
  });
});
