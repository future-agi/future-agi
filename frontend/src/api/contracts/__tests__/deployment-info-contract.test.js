/**
 * Contract tests for the generated deployment info response schema.
 *
 * On Future AGI Cloud the API sends `sdk_urls: null`, because the SDK defaults
 * already point at Cloud; a self-hosted install sends its own API and traces
 * URLs. The generated client must accept both.
 *
 * This file lives outside src/generated/ because codegen replaces that tree.
 */
import { describe, it, expect } from "vitest";
import { ApiDeploymentInfoListResponse } from "src/generated/api-contracts/api.zod";

const response = (sdkUrls) => ({
  status: true,
  result: {
    mode: "oss",
    total_spend_budgets_enforced: false,
    budget_notices_delivered: false,
    host_update_status: false,
    sdk_urls: sdkUrls,
  },
});

describe("generated deployment info response", () => {
  it("accepts null SDK URLs, as sent on Future AGI Cloud", () => {
    const parsed = ApiDeploymentInfoListResponse.parse(response(null));
    expect(parsed.result.sdk_urls).toBeNull();
  });

  it("accepts a self-hosted install's API and traces URLs", () => {
    const urls = {
      api_url: "https://fi.acme.test",
      traces_url: "https://otlp.acme.test",
    };
    const parsed = ApiDeploymentInfoListResponse.parse(response(urls));
    expect(parsed.result.sdk_urls).toEqual(urls);
  });

  it("accepts non-prod Cloud URLs with blank traces_url", () => {
    const urls = {
      api_url: "https://dev.api.futureagi.com",
      traces_url: "",
    };
    const parsed = ApiDeploymentInfoListResponse.parse(response(urls));
    expect(parsed.result.sdk_urls).toEqual(urls);
  });

  it("still rejects a missing or empty URL", () => {
    expect(
      ApiDeploymentInfoListResponse.safeParse(
        response({ api_url: "", traces_url: "https://otlp.acme.test" }),
      ).success,
    ).toBe(false);
    expect(
      ApiDeploymentInfoListResponse.safeParse(
        response({ api_url: "https://fi.acme.test" }),
      ).success,
    ).toBe(false);
  });

  it("requires the sdk_urls field itself", () => {
    const body = response(null);
    delete body.result.sdk_urls;
    expect(ApiDeploymentInfoListResponse.safeParse(body).success).toBe(false);
  });
});
