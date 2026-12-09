import { describe, expect, it } from "vitest";

import {
  REGISTRY_PREFILL_STATE,
  serverIdFromRegistryName,
  serverPrefillOf,
  serverTransportOf,
} from "./registryPrefill";
import { isServerIdAllowed } from "./serverIdRule";

describe("registry entry to server form", () => {
  it.each([
    ["io.github.acme/weather", "weather"],
    ["io.github.acme/Live_Scores", "live_scores"],
    ["com.example/My Server.v2", "my-server-v2"],
    ["io.github.acme/--tools--", "tools"],
    ["io.github.acme/" + "a".repeat(60), "a".repeat(48)],
    ["weather", "weather"],
    ["io.github.acme/...", ""],
    ["", ""],
    [undefined, ""],
  ])("names %s as the server ID %s", (name, id) => {
    expect(serverIdFromRegistryName(name)).toBe(id);
    if (id) expect(isServerIdAllowed(id)).toBe(true);
  });

  it("reads the registry's transports as the gateway's", () => {
    expect(serverTransportOf("streamable-http")).toBe("http");
    expect(serverTransportOf("sse")).toBe("sse");
    expect(serverTransportOf(undefined)).toBe("http");
  });

  it("carries the name, URL, transport and version of an entry", () => {
    expect(
      serverPrefillOf({
        name: "io.github.acme/weather",
        version: "1.2.0",
        remote_url: " https://mcp.acme.com/weather ",
        transport: "sse",
      }),
    ).toEqual({
      serverId: "weather",
      url: "https://mcp.acme.com/weather",
      transport: "sse",
      registryName: "io.github.acme/weather",
      version: "1.2.0",
    });
    expect(REGISTRY_PREFILL_STATE).toBe("mcpServerFromRegistry");
  });
});
