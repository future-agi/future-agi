// Cross-side WS close-code contract tests.
//
// The FE constants in `src/utils/constants.js` and the BE constants in
// `futureagi/sockets/prompt_stream_consumer.py` are a cross-tier wire
// contract with no single source of truth. These tests pin the values on
// both sides — reading the BE file at test time — so drift on EITHER side
// (not just its own snapshot) is caught in CI. The FE test also exercises
// the shared `isAuthFailCloseCode` predicate and drives a real 4003 close
// through `runPromptOverSocket` end-to-end.
//
// If BE close codes change, update both files above and this test.

import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const __testDir = path.dirname(fileURLToPath(import.meta.url));

// runPromptOverSocket reads the stored access token; keep the REST client and
// its dependencies out of these tests.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import { enqueueSnackbar } from "notistack";
import { ACCOUNT_WAIT_INTERVAL_MS } from "src/components/websocket/open-authenticated-socket";
import { WS_CLOSE_CODES } from "src/utils/constants";
import {
  SS_KEY_USER_ID,
  SS_KEY_WS_UID_SUPPORTED,
} from "src/utils/sessionKeys";
import {
  ACCOUNT_SWITCHED_MESSAGE,
  authFailMessage,
  handleAuthFailClose,
  isAuthFailCloseCode,
  runPromptOverSocket,
} from "src/sections/workbench/createPrompt/common";

describe("WS_CLOSE_CODES contract", () => {
  it("has the expected FE numeric values", () => {
    expect(WS_CLOSE_CODES).toEqual({
      UNAUTHENTICATED: 4001,
      PERMISSION_DENIED: 4003,
      NOT_FOUND: 4004,
    });
  });

  it("agrees with the backend WS_CLOSE_CODE_* constants", () => {
    // Physically parse the BE constants module. If either the BE numeric
    // values OR the FE ones drift, this test fails — even if both sides
    // update their own snapshots consistently within themselves.
    const bePath = path.resolve(
      __testDir,
      "../../../../../../futureagi/sockets/prompt_stream_consumer.py",
    );
    const beSource = readFileSync(bePath, "utf8");

    const extract = (name) => {
      const match = beSource.match(
        new RegExp(`^${name}\\s*=\\s*(\\d+)\\s*$`, "m"),
      );
      if (!match) {
        throw new Error(
          `Could not find ${name} in ${bePath} — did the BE constant get renamed?`,
        );
      }
      return Number(match[1]);
    };

    const beValues = {
      UNAUTHENTICATED: extract("WS_CLOSE_CODE_UNAUTHENTICATED"),
      PERMISSION_DENIED: extract("WS_CLOSE_CODE_PERMISSION_DENIED"),
      NOT_FOUND: extract("WS_CLOSE_CODE_NOT_FOUND"),
    };

    expect(WS_CLOSE_CODES).toEqual(beValues);
  });
});

describe("isAuthFailCloseCode", () => {
  it.each([
    [WS_CLOSE_CODES.UNAUTHENTICATED, true],
    [WS_CLOSE_CODES.PERMISSION_DENIED, true],
    [WS_CLOSE_CODES.NOT_FOUND, true],
    [1000, false], // normal close
    [1006, false], // abnormal close (no reason)
    [undefined, false],
  ])("code %s → %s", (code, expected) => {
    expect(isAuthFailCloseCode({ code })).toBe(expected);
  });

  it("returns false on null/undefined event", () => {
    expect(isAuthFailCloseCode(null)).toBe(false);
    expect(isAuthFailCloseCode(undefined)).toBe(false);
  });
});

describe("authFailMessage", () => {
  it("uses the server-supplied reason when present", () => {
    expect(authFailMessage({ code: 4003, reason: "no access" })).toBe(
      "no access",
    );
  });

  it("falls back to a canonical string when reason is missing", () => {
    expect(authFailMessage({ code: 4003 })).toBe("Permission denied");
    expect(authFailMessage({ code: 4003, reason: "" })).toBe(
      "Permission denied",
    );
    expect(authFailMessage(undefined)).toBe("Permission denied");
  });

  it("asks for a reload on the server's account-switch close", () => {
    expect(authFailMessage({ code: 4001, reason: "account_switched" })).toBe(
      ACCOUNT_SWITCHED_MESSAGE,
    );
  });

  it("keeps the generic text for other 4001 closes", () => {
    // SAML revocation and unauthenticated prompt-stream closes send no reason.
    expect(authFailMessage({ code: 4001 })).toBe("Permission denied");
    expect(authFailMessage({ code: 4003, reason: "account_switched" })).toBe(
      "account_switched",
    );
  });
});

describe("runPromptOverSocket — end-to-end auth-fail close handling", () => {
  // These tests reconstruct the shape of the WorkbenchProvider run-block
  // closure (Promise + fallback timer + spinner + socket cleanup) and drive
  // a real 4003 CloseEvent through `runPromptOverSocket`. This is the exact
  // scenario Nikhil asked for: a test that fires 4003 through the wrapper
  // and asserts the permission error surfaces + all state is cleaned up.
  let sockets;
  let originalWebSocket;

  beforeEach(() => {
    sockets = [];
    localStorage.clear();
    sessionStorage.clear();
    originalWebSocket = globalThis.WebSocket;
    class FakeWebSocket {
      constructor(url, protocols) {
        this.url = url;
        this.protocols = protocols;
        this.readyState = 0;
        this.onopen = null;
        this.onmessage = null;
        this.onerror = null;
        this.onclose = null;
        sockets.push(this);
      }
      send() {}
      close() {
        this.readyState = 3;
      }
    }
    globalThis.WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    globalThis.WebSocket = originalWebSocket;
    localStorage.clear();
    sessionStorage.clear();
  });

  const openRun = (token) =>
    runPromptOverSocket({
      url: "ws://test/ws/prompt-stream/?workspace_id=w",
      payload: { type: "run_template" },
      onMessage: vi.fn(),
      onError: vi.fn(),
      onClose: vi.fn(),
      token,
    });

  it("offers the stored access token in the subprotocol, never in the URL", () => {
    // The REST client refreshed storage; the auth context still holds the
    // previous token.
    localStorage.setItem("accessToken", "stored-token==");
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");

    openRun("stale-context-token");

    expect(sockets).toHaveLength(1);
    expect(sockets[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.stored-token%3D%3D",
      "uid.user-a",
    ]);
    const url = new URL(sockets[0].url);
    expect(url.searchParams.has("token")).toBe(false);
    expect(url.searchParams.get("workspace_id")).toBe("w");
  });

  it("falls back to the given token when none is stored", () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "user-a");
    sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");

    openRun("context-token");

    expect(sockets[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.context-token",
      "uid.user-a",
    ]);
  });

  it("waits for the tab's account before opening, then sends the run", () => {
    vi.useFakeTimers();
    try {
      localStorage.setItem("accessToken", "stored-token");
      const socket = openRun(undefined);

      vi.advanceTimersByTime(10 * ACCOUNT_WAIT_INTERVAL_MS);
      expect(sockets).toHaveLength(0);

      sessionStorage.setItem(SS_KEY_USER_ID, "user-a");
      sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
      vi.advanceTimersByTime(ACCOUNT_WAIT_INTERVAL_MS);
      expect(sockets).toHaveLength(1);
      expect(sockets[0].protocols).toEqual([
        "fi.auth.v1",
        "bearer.stored-token",
        "uid.user-a",
      ]);

      // The run is sent once the socket opens.
      sockets[0].send = vi.fn();
      sockets[0].onopen();
      expect(sockets[0].send).toHaveBeenCalledWith(
        JSON.stringify({ type: "run_template" }),
      );
      // Closing the run closes the socket that opened.
      sockets[0].close = vi.fn();
      socket.close();
      expect(sockets[0].close).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("opens without an offer when there is no token, so the server refuses it", () => {
    openRun(undefined);

    expect(sockets[0].protocols).toBeUndefined();
    expect(new URL(sockets[0].url).searchParams.has("token")).toBe(false);
  });

  describe("when another tab may have replaced the shared token", () => {
    beforeEach(() => {
      vi.mocked(enqueueSnackbar).mockClear();
      // This tab shows account A; the stored token is whatever the last
      // sign-in in any tab wrote.
      sessionStorage.setItem(SS_KEY_USER_ID, "user-a");
      sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
      localStorage.setItem("accessToken", "token-b");
    });

    it("offers the tab's account with the token, so the server can refuse another account's token", () => {
      openRun(undefined);

      expect(sockets).toHaveLength(1);
      expect(sockets[0].protocols).toEqual([
        "fi.auth.v1",
        "bearer.token-b",
        "uid.user-a",
      ]);
      const url = new URL(sockets[0].url);
      expect(url.searchParams.has("uid")).toBe(false);
      expect(sockets[0].url).not.toContain("user-a");
    });

    it("shows the reload message and settles the run on the server's 4001", async () => {
      const cleanup = vi.fn();
      const promise = new Promise((resolve, reject) => {
        runPromptOverSocket({
          url: "ws://test/ws/prompt-stream/?workspace_id=w",
          payload: { type: "run_template" },
          onMessage: vi.fn(),
          onError: vi.fn(),
          onClose: (event) => {
            if (!handleAuthFailClose({ event, cleanup, reject })) resolve();
          },
        });
      });

      // The server accepts, then closes: the token is another account's.
      sockets[0].onclose({
        code: WS_CLOSE_CODES.UNAUTHENTICATED,
        reason: "account_switched",
      });

      await expect(promise).rejects.toThrow(ACCOUNT_SWITCHED_MESSAGE);
      expect(cleanup).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(ACCOUNT_SWITCHED_MESSAGE, {
        variant: "error",
      });
      // No retry: only the one socket was ever opened.
      expect(sockets).toHaveLength(1);
    });
  });

  it("stops the spinner, clears the fallback timer, closes the socket, and settles the Promise on a 4003 close", async () => {
    const spinnerOff = vi.fn();
    const socketClosed = vi.fn();
    const fallbackToHttpPolling = vi.fn();
    let fallbackTimerFired = false;

    const promise = new Promise((resolve, reject) => {
      let completed = false;
      const fallbackTimer = setTimeout(() => {
        fallbackTimerFired = true;
        fallbackToHttpPolling();
      }, 50);
      const clearFallbackTimer = () => clearTimeout(fallbackTimer);

      const socket = runPromptOverSocket({
        url: "ws://test",
        payload: { type: "run_template" },
        onMessage: vi.fn(),
        onError: vi.fn(),
        onClose: (event) => {
          if (isAuthFailCloseCode(event)) {
            completed = true;
            clearFallbackTimer();
            socketClosed();
            spinnerOff();
            reject(new Error(authFailMessage(event)));
            return;
          }
          if (!completed) fallbackToHttpPolling();
        },
      });
      // Simulate the wrapper's stored ref (Provider does this too).
      expect(socket).toBeDefined();
    });

    // Drive the auth-fail close.
    sockets[0].onclose({
      code: WS_CLOSE_CODES.PERMISSION_DENIED,
      reason: "no access",
    });

    await expect(promise).rejects.toThrow("no access");
    expect(spinnerOff).toHaveBeenCalledTimes(1);
    expect(socketClosed).toHaveBeenCalledTimes(1);

    // Ensure the fallback timer never fires — this is the leaked-timer
    // regression Nikhil flagged. Wait longer than the timer's 50ms delay.
    await new Promise((r) => setTimeout(r, 80));
    expect(fallbackToHttpPolling).not.toHaveBeenCalled();
    expect(fallbackTimerFired).toBe(false);
  });

  it("falls through to the disconnect branch on a non-auth close (e.g. 1006)", async () => {
    const fallbackToHttpPolling = vi.fn();

    new Promise((_resolve, reject) => {
      runPromptOverSocket({
        url: "ws://test",
        payload: { type: "run_template" },
        onMessage: vi.fn(),
        onError: vi.fn(),
        onClose: (event) => {
          if (isAuthFailCloseCode(event)) {
            reject(new Error(authFailMessage(event)));
            return;
          }
          fallbackToHttpPolling();
        },
      });
    }).catch(() => {}); // swallow — the promise never rejects in this branch

    sockets[0].onclose({ code: 1006, reason: "" });

    expect(fallbackToHttpPolling).toHaveBeenCalledTimes(1);
  });
});
