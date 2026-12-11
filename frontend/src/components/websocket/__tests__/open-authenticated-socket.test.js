import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import {
  authProtocols,
  openAuthenticatedSocket,
} from "src/components/websocket/open-authenticated-socket";

describe("authProtocols", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  afterEach(() => {
    sessionStorage.clear();
  });

  it("offers only the protocol and the token when the tab has no user id", () => {
    expect(authProtocols("padded==")).toEqual([
      "fi.auth.v1",
      "bearer.padded%3D%3D",
    ]);
  });

  it("offers the tab's account id as the third entry when the tab knows it", () => {
    sessionStorage.setItem(
      SS_KEY_USER_ID,
      "0b7c1a52-7a43-4d0e-9a39-3f7f6f1b2c11",
    );

    // Parentheses are not valid in a subprotocol token.
    expect(authProtocols("t(1)")).toEqual([
      "fi.auth.v1",
      "bearer.t%281%29",
      "uid.0b7c1a52-7a43-4d0e-9a39-3f7f6f1b2c11",
    ]);
  });

  it("encodes the account id the way the server decodes it", () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "user (a)+1");

    expect(authProtocols("token")).toEqual([
      "fi.auth.v1",
      "bearer.token",
      "uid.user%20%28a%29%2B1",
    ]);
  });

  it("prefers an account id the caller passes over the stored one", () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");

    expect(authProtocols("token", "user-b")).toEqual([
      "fi.auth.v1",
      "bearer.token",
      "uid.user-b",
    ]);
  });

  it.each(["", "undefined", "null"])(
    "sends no account entry when the stored id is %j",
    (stored) => {
      sessionStorage.setItem(SS_KEY_USER_ID, stored);

      expect(authProtocols("token")).toEqual(["fi.auth.v1", "bearer.token"]);
    },
  );
});

describe("openAuthenticatedSocket", () => {
  let originalWebSocket;
  let opened;

  beforeEach(() => {
    sessionStorage.clear();
    opened = [];
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = class {
      constructor(url, protocols) {
        this.url = url;
        this.protocols = protocols;
        opened.push(this);
      }
    };
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    sessionStorage.clear();
  });

  it("offers the token and the tab's account id, and keeps both out of the URL", () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");

    openAuthenticatedSocket("/ws/connect/", "token-a", {
      organization_id: "org-1",
    });

    expect(opened).toHaveLength(1);
    expect(opened[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.token-a",
      "uid.user-a",
    ]);
    const url = new URL(opened[0].url);
    expect(url.origin).toBe("wss://api.example.test");
    expect([...url.searchParams.keys()]).toEqual(["organization_id"]);
    expect(opened[0].url).not.toContain("token-a");
    expect(opened[0].url).not.toContain("user-a");
  });
});
