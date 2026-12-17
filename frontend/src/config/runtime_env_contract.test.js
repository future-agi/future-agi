import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { describe, expect, it } from "vitest";

const runtimeLimitsSource = readFileSync(
  resolve(cwd(), "src/config/runtime_limits.js"),
  "utf8",
);
const containerEntrypointSource = readFileSync(
  resolve(cwd(), "docker-entrypoint.sh"),
  "utf8",
);
const exampleEnvironmentSource = readFileSync(
  resolve(cwd(), ".env.example"),
  "utf8",
);

const runtimeNames = Array.from(
  runtimeLimitsSource.matchAll(/"(VITE_[A-Z0-9_]+)"/g),
  (match) => match[1],
);

describe("frontend runtime environment contract", () => {
  it.each(runtimeNames)(
    "exposes %s through the container entrypoint",
    (name) => {
      expect(containerEntrypointSource).toMatch(new RegExp(`^${name}$`, "m"));
    },
  );

  // Read by src/sections/skills/utils/origin.js for the skill and context install commands.
  it("exposes VITE_PUBLIC_API_ORIGIN through the container entrypoint", () => {
    expect(containerEntrypointSource).toMatch(/^VITE_PUBLIC_API_ORIGIN$/m);
  });

  // Read by src/sections/gateway/utils/gatewayEndpoint.js to derive self-hosted gateway URLs.
  it("exposes AGENTCC_GATEWAY_PORT through the container entrypoint", () => {
    expect(containerEntrypointSource).toMatch(/^AGENTCC_GATEWAY_PORT$/m);
  });

  // Read by src/config-global.js (runtime first, then the build), so an image
  // built without the reCAPTCHA site key can still be given one.
  it("exposes and documents VITE_GOOGLE_SITE_KEY", () => {
    expect(containerEntrypointSource).toMatch(/^VITE_GOOGLE_SITE_KEY$/m);
    expect(exampleEnvironmentSource).toMatch(/^VITE_GOOGLE_SITE_KEY=/m);
  });

  // Read by insightsHubFlag.js, topicsTabFlag.js, topicsExploreFlag.js,
  // why/whyExplainerFlag.js, skillTracesFlag.js, and config-global.js
  // (runtime first, then build), so one shared frontend image serves all
  // E2E and self-hosted setups.
  it.each([
    "VITE_INSIGHTS_HUB",
    "VITE_TOPICS_TAB",
    "VITE_TOPICS_EXPLORE",
    "VITE_WHY_EXPLAINER",
    "VITE_SKILL_TRACES",
    "VITE_CONTAINER_IMAGE_WORLDS_ENABLED",
  ])("exposes %s through the container entrypoint", (name) => {
    expect(containerEntrypointSource).toMatch(new RegExp(`^${name}$`, "m"));
  });

  it.each(["VITE_OMEGA_CONSOLE", "VITE_OMEGA_CONSOLE_URL"])(
    "exposes and documents %s through the container entrypoint",
    (name) => {
      expect(containerEntrypointSource).toMatch(new RegExp(`^${name}$`, "m"));
      expect(exampleEnvironmentSource).toMatch(new RegExp(`^${name}=`, "m"));
    },
  );

  it.each(runtimeNames)("documents %s in the example environment", (name) => {
    expect(exampleEnvironmentSource).toMatch(new RegExp(`^${name}=`, "m"));
  });
});
