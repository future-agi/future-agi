import { afterEach, describe, expect, it, vi } from "vitest";

type LazyModule = typeof import("src/api/contracts/openapi-contract-lazy");

const freshModule = async (): Promise<LazyModule> => {
  vi.resetModules();
  return import("src/api/contracts/openapi-contract-lazy");
};

const driftedRequest = () => ({
  url: "/tracer/users/",
  method: "post",
  data: { page_size: "not-an-integer" },
});
const driftedResponse = () => ({
  status: 400,
  data: "not-an-error-envelope",
  config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
});
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe("contract checks in production builds", () => {
  it("skip the warn-only checks without loading the contract", async () => {
    vi.stubEnv("MODE", "production");
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const lazy = await freshModule();

    expect(import.meta.env.MODE).toBe("production");
    expect(lazy.requestContractChecksEnabled()).toBe(false);
    expect(lazy.responseContractChecksEnabled()).toBe(false);

    const request = driftedRequest();
    const response = driftedResponse();
    expect(lazy.checkRequestContract(request)).toBe(request);
    expect(lazy.checkResponseContract(response)).toBe(response);
    await settle();

    expect(lazy.loadedOpenApiContract()).toBeUndefined();
    expect(warn).not.toHaveBeenCalled();
  });

  it("still reject response drift when strict responses are enabled", async () => {
    vi.stubEnv("MODE", "production");
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const lazy = await freshModule();

    expect(lazy.requestContractChecksEnabled()).toBe(false);
    expect(lazy.responseContractChecksEnabled()).toBe(true);

    const request = driftedRequest();
    expect(lazy.checkRequestContract(request)).toBe(request);
    await expect(
      Promise.resolve().then(() =>
        lazy.checkResponseContract(driftedResponse()),
      ),
    ).rejects.toMatchObject({
      name: "ApiContractValidationError",
      details: { kind: "response" },
    });
    expect(lazy.loadedOpenApiContract()).toBeDefined();

    // Once loaded, the check runs synchronously.
    expect(() => lazy.checkResponseContract(driftedResponse())).toThrow(
      "response contract validation failed",
    );
    expect(warn).not.toHaveBeenCalled();
  });
});

describe("contract checks in development builds", () => {
  it("load the contract up front and check synchronously", async () => {
    vi.stubEnv("MODE", "development");
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const lazy = await freshModule();

    expect(lazy.loadedOpenApiContract()).toBeDefined();
    expect(lazy.requestContractChecksEnabled()).toBe(true);
    expect(lazy.responseContractChecksEnabled()).toBe(true);
    expect(() => lazy.checkRequestContract(driftedRequest())).toThrow(
      "request body contract validation failed",
    );

    const response = driftedResponse();
    expect(lazy.checkResponseContract(response)).toBe(response);
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("response contract validation failed"),
      expect.objectContaining({ kind: "response" }),
    );
  });

  it("can reject response drift when strict responses are enabled", async () => {
    vi.stubEnv("MODE", "development");
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
    const lazy = await freshModule();

    expect(() => lazy.checkResponseContract(driftedResponse())).toThrow(
      "response contract validation failed",
    );
  });
});

describe("contract checks in tests", () => {
  it("load the contract on the first check, then check synchronously", async () => {
    expect(import.meta.env.MODE).toBe("test");
    const lazy = await freshModule();

    expect(lazy.loadedOpenApiContract()).toBeUndefined();
    expect(lazy.requestContractChecksEnabled()).toBe(true);
    await expect(
      Promise.resolve().then(() => lazy.checkRequestContract(driftedRequest())),
    ).rejects.toThrow("request body contract validation failed");
    expect(lazy.loadedOpenApiContract()).toBeDefined();

    expect(() => lazy.checkRequestContract(driftedRequest())).toThrow(
      "request body contract validation failed",
    );
  });
});
