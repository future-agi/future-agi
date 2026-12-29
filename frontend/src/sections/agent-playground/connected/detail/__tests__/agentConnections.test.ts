import { describe, it, expect } from "vitest";
import {
  currentEndpointMaskedKey,
  endpointTransportOf,
  isEndpointKeyReentryError,
  isSameEndpointOrigin,
} from "../agentConnections";

describe("isSameEndpointOrigin", () => {
  it("treats path-only, host-case, and default-port changes as the same origin", () => {
    expect(
      isSameEndpointOrigin(
        "https://orders.example.com/v1/chat",
        "https://Orders.Example.com:443/v2/chat/completions",
      ),
    ).toBe(true);
    expect(
      isSameEndpointOrigin(
        "http://orders.example.com:80/v1",
        "http://orders.example.com/v2?mode=fast",
      ),
    ).toBe(true);
  });

  it("detects host, scheme, and non-default port changes as a moved endpoint", () => {
    expect(
      isSameEndpointOrigin(
        "https://orders.example.com/v1/chat",
        "https://api.example.com/v1/chat",
      ),
    ).toBe(false);
    expect(
      isSameEndpointOrigin(
        "https://orders.example.com/v1/chat",
        "http://orders.example.com/v1/chat",
      ),
    ).toBe(false);
    expect(
      isSameEndpointOrigin(
        "https://orders.example.com/v1/chat",
        "https://orders.example.com:8443/v1/chat",
      ),
    ).toBe(false);
  });

  it("treats a missing initial URL or ambiguous URL syntax as a moved endpoint", () => {
    expect(isSameEndpointOrigin("", "https://orders.example.com/v1/chat")).toBe(
      false,
    );
    expect(
      isSameEndpointOrigin(null, "https://orders.example.com/v1/chat"),
    ).toBe(false);
    expect(
      isSameEndpointOrigin(
        "https://user:pass@orders.example.com/v1/chat",
        "https://orders.example.com/v2/chat",
      ),
    ).toBe(false);
    expect(
      isSameEndpointOrigin(
        "https://orders.example.com/v1/chat",
        "https://orders.example.com\\@evil.example.com/v1/chat",
      ),
    ).toBe(false);
  });
});

describe("currentEndpointMaskedKey", () => {
  it("reads masked keys from version or agent detail and trims blanks", () => {
    expect(
      currentEndpointMaskedKey({
        id: "a1",
        name: "Chat",
        apiKey: "sk-a...9f2c",
      }),
    ).toBe("sk-a...9f2c");
    expect(
      currentEndpointMaskedKey(
        { id: "a1", name: "Chat", apiKey: null },
        { apiKey: "********" },
      ),
    ).toBe("********");
    expect(
      currentEndpointMaskedKey({ id: "a1", name: "Chat", apiKey: "   " }),
    ).toBeNull();
  });
});

describe("isEndpointKeyReentryError", () => {
  it("matches backend API key re-entry errors", () => {
    expect(
      isEndpointKeyReentryError({
        response: {
          data: {
            message:
              "Enter the API key again to change where the endpoint URL connects.",
          },
        },
      }),
    ).toBe(true);
    expect(
      isEndpointKeyReentryError({
        message: "Enter a valid URL.",
      }),
    ).toBe(false);
  });
});

describe("endpointTransportOf", () => {
  it("reads WebSocket from a ws or wss URL and HTTP from anything else", () => {
    expect(endpointTransportOf(" WSS://agent.example.com/s ")).toBe(
      "websocket",
    );
    expect(endpointTransportOf("ws://agent.example.com/s")).toBe("websocket");
    expect(endpointTransportOf("https://agent.example.com/s")).toBe("http");
    expect(endpointTransportOf(null)).toBe("http");
  });
});
