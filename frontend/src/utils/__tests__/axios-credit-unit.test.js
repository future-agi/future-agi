import { AxiosHeaders } from "axios";
import { describe, expect, it, vi } from "vitest";

vi.mock("../recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));

import axiosInstance from "../axios";

const unitSent = async (config) => {
  const request = { method: "get", headers: new AxiosHeaders(), ...config };
  await axiosInstance.interceptors.request.handlers
    .find((handler) => handler.fulfilled)
    .fulfilled(request);
  return request.headers.get("X-FI-Credit-Unit");
};

describe("the unit of simulation credits", () => {
  it.each([
    "/simulate/api/run-policy/",
    "/simulate/v3/test-executions/7f9d0f16-9d42-48b6-9bb8-44cdb1a9c0ab/calls/",
    "https://api.acme.test/simulate/api/run-policy/",
  ])("is named on a read of %s", async (url) => {
    expect(await unitSent({ url })).toBe("usd_1");
  });

  it("is named on a saved run limit", async () => {
    const unit = await unitSent({
      url: "/simulate/api/run-policy/",
      method: "put",
      data: { max_run_credits: 5 },
    });
    expect(unit).toBe("usd_1");
  });

  it("is not named on other calls", async () => {
    expect(await unitSent({ url: "/accounts/user-info/" })).toBeUndefined();
  });
});
