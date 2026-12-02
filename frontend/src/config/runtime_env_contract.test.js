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

  it.each(runtimeNames)("documents %s in the example environment", (name) => {
    expect(exampleEnvironmentSource).toMatch(new RegExp(`^${name}=`, "m"));
  });
});
