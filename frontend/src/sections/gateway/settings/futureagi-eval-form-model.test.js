import { describe, it, expect } from "vitest";
import { isCloudFutureAgiBaseUrl } from "./guardrailChecks";

describe("OME-1802: futureagi-eval form model", () => {
  it("flags Future AGI Cloud URLs and permits empty or self-hosted URLs", () => {
    expect(isCloudFutureAgiBaseUrl("https://api.futureagi.com")).toBe(true);
    expect(isCloudFutureAgiBaseUrl("https://api.futureagi.com/v1")).toBe(true);
    expect(isCloudFutureAgiBaseUrl("http://api.futureagi.com")).toBe(true);
    expect(isCloudFutureAgiBaseUrl("http://localhost:8000")).toBe(false);
    expect(isCloudFutureAgiBaseUrl("http://127.0.0.1:8000")).toBe(false);
    expect(isCloudFutureAgiBaseUrl("https://evals.internal.example")).toBe(false);
    expect(isCloudFutureAgiBaseUrl("")).toBe(false);
    expect(isCloudFutureAgiBaseUrl(null)).toBe(false);
  });
});
