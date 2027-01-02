import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  resetGatewayProbe,
  settleGatewayProbe,
} from "../gatewayProbe";
import {
  PRODUCT,
  hostReturnPath,
  isAgentInfrastructurePath,
  isConsolePath,
  isOmegaLandingAvailable,
  isOmegaShellPath,
  isTransientLandingPath,
  lastProductStorageKey,
  pathForProduct,
  productForPath,
  readLastProduct,
  recordableProductForPath,
  rememberHostPath,
  rememberLastProductForPath,
  resetHostPathForTests,
  resolveSectionLandingPath,
  writeLastProduct,
} from "../products";
import { ensureWebStorage } from "./test-providers";

const setSwitch = (value) => {
  window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: value };
};

describe("product routing", () => {
  beforeEach(() => {
    ensureWebStorage();
    localStorage.clear();
  });

  afterEach(() => {
    resetHostPathForTests();
    resetGatewayProbe();
    delete window.__FUTURE_AGI_CONFIG__;
    vi.restoreAllMocks();
  });

  it("belongs to Future AGI on console paths while the console is off", () => {
    setSwitch("0");
    expect(productForPath("/dashboard/console")).toBe(PRODUCT.FUTURE_AGI);
    expect(productForPath("/dashboard/console/agents/a1")).toBe(
      PRODUCT.FUTURE_AGI,
    );
    setSwitch("1");
    expect(productForPath("/dashboard/console")).toBe(PRODUCT.OMEGA_CONSOLE);
  });

  it("derives the product from the route only", () => {
    setSwitch("1");
    expect(productForPath("/dashboard/console")).toBe(PRODUCT.OMEGA_CONSOLE);
    expect(productForPath("/dashboard/console/agents/a1")).toBe(
      PRODUCT.OMEGA_CONSOLE,
    );
    expect(productForPath("/dashboard/develop")).toBe(PRODUCT.FUTURE_AGI);
    expect(productForPath("/dashboard/deployments")).toBe(PRODUCT.FUTURE_AGI);
    // A prefix that is not a whole segment is not the Console.
    expect(isConsolePath("/dashboard/consoles")).toBe(false);
  });

  it("marks only the new routes as Agent infrastructure", () => {
    for (const path of [
      "/dashboard/studio",
      "/dashboard/studio/local/runs",
      "/dashboard/deployments",
      "/dashboard/deployments/new",
      "/dashboard/deployments/dep_1/logs",
      "/dashboard/sandboxes",
      "/dashboard/sandboxes/sbx_1/files",
      "/dashboard/settings/sandboxes",
      "/dashboard/hub",
      "/dashboard/hub/future-agi/first-agent/files",
      "/dashboard/hub/review/reports",
    ]) {
      expect(isAgentInfrastructurePath(path)).toBe(true);
      expect(isOmegaShellPath(path)).toBe(true);
    }
    for (const path of [
      "/dashboard/develop",
      "/dashboard/observe",
      "/dashboard/agents",
      "/dashboard/studios",
      "/dashboard/hubs",
      "/dashboard/settings/profile-settings",
      "/dashboard/settings/integrations",
      "/dashboard/settings/sandboxes-old",
    ]) {
      expect(isAgentInfrastructurePath(path)).toBe(false);
    }
    expect(isOmegaShellPath("/dashboard/console/inbox")).toBe(true);
  });

  it("returns to the last Future AGI page, never to a Console or transient landing page, isolated per user", () => {
    expect(hostReturnPath()).toBe("/dashboard/develop");
    rememberHostPath("/dashboard/observe");
    rememberHostPath("/dashboard/home");
    rememberHostPath("/dashboard");
    rememberHostPath("/dashboard/console/agents");
    rememberHostPath("/auth/jwt/login");
    expect(hostReturnPath()).toBe("/dashboard/observe");
    expect(pathForProduct(PRODUCT.FUTURE_AGI)).toBe("/dashboard/observe");
    expect(pathForProduct(PRODUCT.OMEGA_CONSOLE)).toBe("/dashboard/console");

    rememberHostPath("/dashboard/evaluations", "user-a");
    rememberHostPath("/dashboard/prompts", "user-b");
    expect(hostReturnPath("user-a")).toBe("/dashboard/evaluations");
    expect(pathForProduct(PRODUCT.FUTURE_AGI, "user-a")).toBe(
      "/dashboard/evaluations",
    );
    expect(hostReturnPath("user-b")).toBe("/dashboard/prompts");
    expect(pathForProduct(PRODUCT.FUTURE_AGI, "user-b")).toBe(
      "/dashboard/prompts",
    );
    expect(hostReturnPath("user-c")).toBe("/dashboard/develop");
  });

  it("scopes remembered last-opened product per user ID and validates values strictly", () => {
    expect(lastProductStorageKey("user-1")).toBe("fi:last-product:user-1");
    expect(lastProductStorageKey(42)).toBe("fi:last-product:42");
    expect(lastProductStorageKey("")).toBeNull();
    expect(lastProductStorageKey(null)).toBeNull();

    expect(readLastProduct("user-1")).toBeNull();
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    writeLastProduct("user-2", PRODUCT.OMEGA_CONSOLE);
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);
    expect(readLastProduct("user-2")).toBe(PRODUCT.OMEGA_CONSOLE);
    expect(readLastProduct("user-3")).toBeNull();

    // Unknown or corrupted values are rejected and ignored.
    writeLastProduct("user-1", "invalid-product");
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);
    localStorage.setItem("fi:last-product:user-1", "unexpected");
    expect(readLastProduct("user-1")).toBeNull();

    // Missing user ID never writes to storage.
    writeLastProduct(null, PRODUCT.AI_GATEWAY);
    expect(localStorage.getItem("fi:last-product:null")).toBeNull();
  });

  it("handles localStorage errors without throwing", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("denied");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });

    expect(readLastProduct("user-1")).toBeNull();
    expect(() => writeLastProduct("user-1", PRODUCT.AI_GATEWAY)).not.toThrow();
  });

  it("never records transient, non-section, or closed/disabled Console routes", () => {
    setSwitch("1");
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    for (const transient of [
      "/",
      "/dashboard",
      "/dashboard/",
      "/dashboard/home",
      "/dashboard/home/",
      "/dashboard/squad",
      "/dashboard/squad/agents/1",
      "/auth/jwt/login",
      "/auth/jwt/setup-org",
      "/404",
      "/setup",
      "/setup-org",
      "/mcp/authorize",
      "/gateway/mcp/authorize",
      "/console",
      "/console/chat",
    ]) {
      expect(isTransientLandingPath(transient)).toBe(true);
      expect(recordableProductForPath(transient)).toBeNull();
      expect(rememberLastProductForPath("user-1", transient)).toBeNull();
    }

    // Console route while closed/paused/unavailable/off (consoleOpen=false) is never recorded.
    expect(
      recordableProductForPath("/dashboard/console/chat", {
        consoleOpen: false,
      }),
    ).toBeNull();
    expect(
      rememberLastProductForPath("user-1", "/dashboard/console/chat", {
        consoleOpen: false,
      }),
    ).toBeNull();

    // Stored section remains intact after transient and closed Console paths.
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);

    // Console route with switch off is never recorded even if consoleOpen=true.
    setSwitch("0");
    expect(
      recordableProductForPath("/dashboard/console/chat", {
        consoleOpen: true,
      }),
    ).toBeNull();
  });

  it("records Future AGI, AI Gateway, and open Omega Console sections on navigation", () => {
    setSwitch("1");
    expect(
      rememberLastProductForPath("user-1", "/dashboard/falcon-ai"),
    ).toBe(PRODUCT.FUTURE_AGI);
    expect(readLastProduct("user-1")).toBe(PRODUCT.FUTURE_AGI);

    expect(
      rememberLastProductForPath("user-1", "/dashboard/gateway/logs"),
    ).toBe(PRODUCT.AI_GATEWAY);
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);

    expect(
      rememberLastProductForPath("user-1", "/dashboard/console/chat", {
        consoleOpen: true,
      }),
    ).toBe(PRODUCT.OMEGA_CONSOLE);
    expect(readLastProduct("user-1")).toBe(PRODUCT.OMEGA_CONSOLE);

    // Visiting a Future AGI page later updates the section back to Future AGI.
    expect(rememberLastProductForPath("user-1", "/dashboard/observe")).toBe(
      PRODUCT.FUTURE_AGI,
    );
    expect(readLastProduct("user-1")).toBe(PRODUCT.FUTURE_AGI);
  });

  it("resolves synchronous landing paths defaulting to Future AGI", () => {
    // First visit with known user always opens Future AGI even when Omega is enabled.
    expect(
      resolveSectionLandingPath({
        isOSS: false,
        userId: "user-1",
        omegaEnabled: true,
      }),
    ).toBe("/dashboard/falcon-ai");
    expect(
      resolveSectionLandingPath({
        isOSS: true,
        userId: "user-1",
        omegaEnabled: true,
      }),
    ).toBe("/dashboard/get-started");

    // Remembered AI Gateway opens AI Gateway regardless of Omega flag.
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    expect(
      resolveSectionLandingPath({
        isOSS: false,
        userId: "user-1",
        omegaEnabled: false,
      }),
    ).toBe("/dashboard/gateway");
    expect(
      resolveSectionLandingPath({
        isOSS: true,
        userId: "user-1",
        omegaEnabled: true,
      }),
    ).toBe("/dashboard/gateway");

    // Remembered Omega Console routes to /dashboard/home only when enabled; fails closed otherwise.
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    expect(
      resolveSectionLandingPath({
        isOSS: false,
        userId: "user-1",
        omegaEnabled: true,
      }),
    ).toBe("/dashboard/home");
    expect(
      resolveSectionLandingPath({
        isOSS: false,
        userId: "user-1",
        omegaEnabled: false,
      }),
    ).toBe("/dashboard/falcon-ai");
    expect(
      resolveSectionLandingPath({
        isOSS: true,
        userId: "user-1",
        omegaEnabled: false,
      }),
    ).toBe("/dashboard/get-started");
  });

  it("treats Omega landing as available when enabled or while AUTO probe is in flight", () => {
    setSwitch("0");
    expect(isOmegaLandingAvailable()).toBe(false);

    setSwitch("1");
    expect(isOmegaLandingAvailable()).toBe(true);

    // AUTO + IDLE -> not available; AUTO + CHECKING -> available so /dashboard/home waits.
    setSwitch("");
    resetGatewayProbe();
    expect(isOmegaLandingAvailable()).toBe(false);

    settleGatewayProbe({ fetchImpl: () => new Promise(() => {}) });
    expect(isOmegaLandingAvailable()).toBe(true);
  });
});
