import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("src/routes/paths", () => ({
  paths: { dashboard: { falconAI: "/dashboard/falcon-ai" } },
}));

const originalRuntimeConfig = window.__FUTURE_AGI_CONFIG__;
const keyName = "VITE_POSTHOG_KEY";
const hostName = "VITE_POSTHOG_HOST";

// Distinct values per name and per source, so a value read from the wrong
// name or the wrong source fails the assertion.
const buildEnv = {
  [keyName]: "phc_synthetic_build_key",
  [hostName]: "https://build-posthog.example.invalid",
};
const runtimeConfig = {
  [keyName]: "phc_synthetic_runtime_key",
  [hostName]: "https://runtime-posthog.example.invalid",
};

// POSTHOG_KEY and POSTHOG_HOST are module-level constants, so each case
// re-imports config-global after setting the runtime bootstrap and build env.
async function loadConfig(runtime, build = buildEnv) {
  vi.resetModules();
  if (runtime === undefined) delete window.__FUTURE_AGI_CONFIG__;
  else window.__FUTURE_AGI_CONFIG__ = runtime;
  vi.stubEnv(keyName, build[keyName]);
  vi.stubEnv(hostName, build[hostName]);
  return import("./config-global");
}

afterEach(() => {
  vi.unstubAllEnvs();
  if (originalRuntimeConfig === undefined) delete window.__FUTURE_AGI_CONFIG__;
  else window.__FUTURE_AGI_CONFIG__ = originalRuntimeConfig;
  vi.resetModules();
});

describe.each([
  ["POSTHOG_KEY", keyName],
  ["POSTHOG_HOST", hostName],
])("%s runtime read order", (exportName, envName) => {
  it("uses a nonblank runtime value ahead of the build value", async () => {
    const config = await loadConfig(runtimeConfig);
    expect(config[exportName]).toBe(runtimeConfig[envName]);
  });

  it("uses the build value when no runtime bootstrap exists", async () => {
    const config = await loadConfig(undefined);
    expect(config[exportName]).toBe(buildEnv[envName]);
  });

  it("uses the build value when the runtime bootstrap does not set it", async () => {
    const config = await loadConfig({});
    expect(config[exportName]).toBe(buildEnv[envName]);
  });

  it.each(["", " ", "   ", "\t\n"])(
    "ignores the blank runtime value %j and uses the build value",
    async (blank) => {
      // The other name keeps its nonblank runtime value, so only this one
      // falls back.
      const config = await loadConfig({ ...runtimeConfig, [envName]: blank });
      expect(config[exportName]).toBe(buildEnv[envName]);
    },
  );
});
