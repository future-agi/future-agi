import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

import {
  SS_KEY_USER_ID,
  SS_KEY_WS_UID_SUPPORTED,
} from "src/utils/sessionKeys";
import {
  ACCOUNT_WAIT_INTERVAL_MS,
  ACCOUNT_WAIT_TIMEOUT_MS,
  authProtocols,
  isWsUidSupported,
  openAuthenticatedSocket,
  openSocketWithToken,
  recordWsUidCapability,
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

  it("offers the tab's account id as the third entry when the backend advertises support", () => {
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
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

  it("offers only two entries to an older backend that did not advertise uid support", () => {
    recordWsUidCapability({});
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");

    expect(isWsUidSupported()).toBe(false);
    expect(authProtocols("token")).toEqual(["fi.auth.v1", "bearer.token"]);
  });

  it("encodes the account id the way the server decodes it", () => {
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
    sessionStorage.setItem(SS_KEY_USER_ID, "user (a)+1");

    expect(authProtocols("token")).toEqual([
      "fi.auth.v1",
      "bearer.token",
      "uid.user%20%28a%29%2B1",
    ]);
  });

  it("prefers an account id the caller passes over the stored one", () => {
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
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
      sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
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

  it("offers the token and the tab's account id when advertised, and keeps both out of the URL", () => {
    recordWsUidCapability({ "x-fi-ws-auth-uid": "1" });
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

  it("sends two entries to an older backend without the capability header", () => {
    recordWsUidCapability({});
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");

    openAuthenticatedSocket("/ws/connect/", "token-a");

    expect(opened).toHaveLength(1);
    expect(opened[0].protocols).toEqual(["fi.auth.v1", "bearer.token-a"]);
  });

  it.each([4003, 4001, 1006, 1011])(
    "does not downgrade the three-entry offer after close code %i",
    (closeCode) => {
      recordWsUidCapability({ "x-fi-ws-auth-uid": "1" });
      sessionStorage.setItem(SS_KEY_USER_ID, "user-a");

      const first = openAuthenticatedSocket("/ws/connect/", "token-a");
      first.onclose?.({ code: closeCode });

      openAuthenticatedSocket("/ws/connect/", "token-a");

      expect(opened).toHaveLength(2);
      expect(opened[1].protocols).toEqual([
        "fi.auth.v1",
        "bearer.token-a",
        "uid.user-a",
      ]);
      expect(isWsUidSupported()).toBe(true);
    },
  );
});

describe("a signed-in tab that does not know its account yet", () => {
  const URL_ = "wss://api.example.test/ws/connect/";
  let originalWebSocket;
  let opened;

  beforeEach(() => {
    vi.useFakeTimers();
    sessionStorage.clear();
    opened = [];
    originalWebSocket = globalThis.WebSocket;
    globalThis.WebSocket = class {
      constructor(url, protocols) {
        this.url = url;
        this.protocols = protocols;
        this.readyState = 0;
        this.sent = [];
        this.closedWith = null;
        opened.push(this);
      }

      send(data) {
        this.sent.push(data);
      }

      close(code) {
        this.closedWith = code;
        this.readyState = 3;
      }
    };
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
    sessionStorage.clear();
  });

  const storeAccountAndWait = () => {
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");
    vi.advanceTimersByTime(ACCOUNT_WAIT_INTERVAL_MS);
  };

  it("opens no socket until the account id is stored, then offers it", () => {
    const socket = openAuthenticatedSocket("/ws/connect/", "token-a");

    vi.advanceTimersByTime(10 * ACCOUNT_WAIT_INTERVAL_MS);
    expect(opened).toHaveLength(0);
    expect(socket.readyState).toBe(0);

    storeAccountAndWait();
    expect(opened).toHaveLength(1);
    expect(opened[0].url).toBe(URL_);
    expect(opened[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.token-a",
      "uid.user-a",
    ]);

    // It opens once, however long the page keeps running.
    vi.advanceTimersByTime(10 * ACCOUNT_WAIT_INTERVAL_MS);
    expect(opened).toHaveLength(1);
  });

  it("passes the socket's events to handlers attached while it waited", () => {
    const socket = openSocketWithToken(URL_, "token-a");
    const onopen = vi.fn();
    const onmessage = vi.fn();
    const onclose = vi.fn();
    socket.onopen = onopen;
    socket.onmessage = onmessage;
    socket.addEventListener("close", onclose);

    storeAccountAndWait();
    const real = opened[0];
    real.readyState = 1;
    real.onopen({ type: "open" });
    socket.send("hello");
    real.onmessage({ data: "frame" });
    real.readyState = 3;
    real.onclose({ code: 4003 });

    expect(onopen).toHaveBeenCalledTimes(1);
    expect(onmessage).toHaveBeenCalledWith({ data: "frame" });
    expect(onclose).toHaveBeenCalledWith({ code: 4003 });
    expect(real.sent).toEqual(["hello"]);
    expect(socket.readyState).toBe(3);

    socket.close(1000);
    expect(real.closedWith).toBe(1000);
  });

  it("never opens a socket closed while it waited", () => {
    const socket = openSocketWithToken(URL_, "token-a");

    socket.close();
    storeAccountAndWait();

    expect(opened).toHaveLength(0);
    expect(socket.readyState).toBe(3);
  });

  it("opens at once when the tab already knows its account", () => {
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");

    openSocketWithToken(URL_, "token-a");

    expect(opened).toHaveLength(1);
    expect(opened[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.token-a",
      "uid.user-a",
    ]);
  });

  it("invokes onclose and close listeners when closed while waiting", () => {
    const socket = openSocketWithToken(URL_, "token-a");
    const onclose = vi.fn();
    const listener = vi.fn();
    socket.onclose = onclose;
    socket.addEventListener("close", listener);

    socket.close(1000, "stopped");
    socket.close(1000, "stopped");

    expect(opened).toHaveLength(0);
    expect(socket.readyState).toBe(3);
    expect(onclose).toHaveBeenCalledTimes(1);
    expect(onclose).toHaveBeenCalledWith({
      code: 1000,
      reason: "stopped",
      wasClean: true,
    });
    expect(listener).toHaveBeenCalledTimes(1);
  });

  it("stops waiting and closes after ACCOUNT_WAIT_TIMEOUT_MS when no account arrives", () => {
    const socket = openSocketWithToken(URL_, "token-a");
    const onclose = vi.fn();
    socket.onclose = onclose;

    vi.advanceTimersByTime(ACCOUNT_WAIT_TIMEOUT_MS);
    storeAccountAndWait();

    expect(opened).toHaveLength(0);
    expect(socket.readyState).toBe(3);
    expect(onclose).toHaveBeenCalledTimes(1);
    expect(onclose).toHaveBeenCalledWith({
      code: 1006,
      reason: "Account wait timed out",
      wasClean: false,
    });
  });

  it("opens at once without an offer when there is no session", () => {
    openSocketWithToken(URL_, undefined);

    expect(opened).toHaveLength(1);
    expect(opened[0].protocols).toBeUndefined();
  });
});
