import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";

import { afterEach, describe, expect, it } from "vitest";

import {
  DEFAULT_CODING_AGENT_IMAGE,
  getTemplateCatalogMeta,
  resolveCodingAgentImage,
} from "../api/templateCatalog";

describe("Configurable coding-agent sandbox template", () => {
  afterEach(() => {
    delete globalThis.__FUTURE_AGI_CONFIG__;
  });

  it("uses the image the server was started with before the build's", () => {
    const build = { VITE_OMEGA_CODING_AGENT_IMAGE: "example.com/built:1" };
    globalThis.__FUTURE_AGI_CONFIG__ = {
      VITE_OMEGA_CODING_AGENT_IMAGE: "example.com/started:2",
    };
    expect(resolveCodingAgentImage(build, undefined)).toBe(
      "example.com/started:2",
    );
    // The container writes an unset name as an empty value.
    globalThis.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CODING_AGENT_IMAGE: "" };
    expect(resolveCodingAgentImage(build, undefined)).toBe(
      "example.com/built:1",
    );
    expect(
      readFileSync(resolve(cwd(), "docker-entrypoint.sh"), "utf8"),
    ).toMatch(/^VITE_OMEGA_CODING_AGENT_IMAGE$/m);
  });

  it("falls back to DEFAULT_CODING_AGENT_IMAGE when no override is configured", () => {
    expect(resolveCodingAgentImage({}, undefined)).toBe(
      DEFAULT_CODING_AGENT_IMAGE,
    );
  });

  it("prefers runtime config over VITE_OMEGA_CODING_AGENT_IMAGE env override", () => {
    expect(
      resolveCodingAgentImage(
        {
          VITE_OMEGA_CODING_AGENT_IMAGE: "registry.example.com/omega/agent:2.0",
        },
        undefined,
      ),
    ).toBe("registry.example.com/omega/agent:2.0");

    expect(
      resolveCodingAgentImage(
        {
          VITE_OMEGA_CODING_AGENT_IMAGE: "registry.example.com/omega/agent:2.0",
        },
        { codingAgentImage: "ghcr.io/future-agi/coding-agent:3.1" },
      ),
    ).toBe("ghcr.io/future-agi/coding-agent:3.1");
  });

  it("rejects malformed image references and falls back safely", () => {
    expect(
      resolveCodingAgentImage(
        {
          VITE_OMEGA_CODING_AGENT_IMAGE: "invalid image with spaces; rm -rf /",
        },
        undefined,
      ),
    ).toBe(DEFAULT_CODING_AGENT_IMAGE);
  });

  it("registers the configured image under coding-agent metadata in getTemplateCatalogMeta", () => {
    const customImage = "ghcr.io/future-agi/coding-agent:v4";
    const meta = getTemplateCatalogMeta(
      { VITE_OMEGA_CODING_AGENT_IMAGE: customImage },
      undefined,
    );
    expect(meta[customImage]).toMatchObject({
      id: "coding-agent",
      name: "Coding Agent",
    });
    expect(meta[DEFAULT_CODING_AGENT_IMAGE]).toBeUndefined();
  });
});
