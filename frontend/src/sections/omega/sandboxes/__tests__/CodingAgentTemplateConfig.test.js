import { describe, expect, it } from "vitest";

import {
  DEFAULT_CODING_AGENT_IMAGE,
  getTemplateCatalogMeta,
  resolveCodingAgentImage,
} from "../api/templateCatalog";

describe("Configurable coding-agent sandbox template", () => {
  it("falls back to DEFAULT_CODING_AGENT_IMAGE when no override is configured", () => {
    expect(resolveCodingAgentImage({}, undefined)).toBe(
      DEFAULT_CODING_AGENT_IMAGE,
    );
  });

  it("prefers runtime config over VITE_OMEGA_CODING_AGENT_IMAGE env override", () => {
    expect(
      resolveCodingAgentImage(
        { VITE_OMEGA_CODING_AGENT_IMAGE: "registry.example.com/omega/agent:2.0" },
        undefined,
      ),
    ).toBe("registry.example.com/omega/agent:2.0");

    expect(
      resolveCodingAgentImage(
        { VITE_OMEGA_CODING_AGENT_IMAGE: "registry.example.com/omega/agent:2.0" },
        { codingAgentImage: "ghcr.io/future-agi/coding-agent:3.1" },
      ),
    ).toBe("ghcr.io/future-agi/coding-agent:3.1");
  });

  it("rejects malformed image references and falls back safely", () => {
    expect(
      resolveCodingAgentImage(
        { VITE_OMEGA_CODING_AGENT_IMAGE: "invalid image with spaces; rm -rf /" },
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
