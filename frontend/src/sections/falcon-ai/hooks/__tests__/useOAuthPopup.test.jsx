import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

import { repeatsStoredError, useOAuthPopup } from "../useOAuthPopup";

// The callback page is served by the API host.
vi.mock("src/config-global", () => ({ HOST_API: "https://api.example.test" }));

const AUTH_URL = "https://auth.example.test/authorize?x=1";
const SUCCESS = { type: "falcon_oauth_callback", status: "success" };

// `source` is set after construction: jsdom only accepts real windows there.
const post = async (source, origin, data = SUCCESS) => {
  const event = new MessageEvent("message", { data, origin });
  Object.defineProperty(event, "source", { value: source });
  await act(async () => {
    window.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

describe("useOAuthPopup callback checks", () => {
  let openSpy;
  let popup;
  let onCallback;
  let view;

  beforeEach(() => {
    popup = { closed: false };
    onCallback = vi.fn();
    openSpy = vi.spyOn(window, "open").mockReturnValue(popup);
    view = renderHook(() => useOAuthPopup({ onCallback }));
    act(() => {
      view.result.current.startSignIn("c1", AUTH_URL);
    });
    expect(openSpy).toHaveBeenCalledTimes(1);
  });

  afterEach(() => {
    view.unmount();
    openSpy.mockRestore();
  });

  it("ignores the popup's message from an authorization server's page", async () => {
    // The popup first visits a server the user chose; its page runs inside
    // the popup and passes the source check.
    await post(popup, "https://auth.attacker.test");
    expect(onCallback).not.toHaveBeenCalled();
  });

  it.each(["null", "", "not a url", undefined])(
    "rejects an opaque or unparsable origin (%s)",
    async (origin) => {
      await post(popup, origin);
      expect(onCallback).not.toHaveBeenCalled();
    },
  );

  it("ignores the API host's origin from a window that is not the popup", async () => {
    await post(window, "https://api.example.test");
    expect(onCallback).not.toHaveBeenCalled();
  });

  it("accepts the popup's message from the API host", async () => {
    await post(popup, "https://api.example.test", {
      ...SUCCESS,
      status: "error",
      message: "Consent was denied.",
    });
    expect(onCallback).toHaveBeenCalledTimes(1);
    expect(onCallback).toHaveBeenCalledWith({
      connectorId: "c1",
      status: "error",
      message: "Consent was denied.",
    });
  });

  it("never accepts an http origin when the API itself is https", async () => {
    await post(popup, "http://api.example.test");
    expect(onCallback).not.toHaveBeenCalled();
  });

  it("does not treat another port on the API host as the API", async () => {
    await post(popup, "https://api.example.test:8443");
    expect(onCallback).not.toHaveBeenCalled();
  });

  it("keeps believing the popup after a rejected message", async () => {
    await post(popup, "https://auth.attacker.test");
    await post(popup, "https://api.example.test");
    expect(onCallback).toHaveBeenCalledTimes(1);
  });

  it("gives each attempt its own window, so an earlier one cannot settle a later one", async () => {
    popup.close = vi.fn();
    const second = { closed: false };
    openSpy.mockReturnValue(second);
    act(() => {
      view.result.current.startSignIn("c2", AUTH_URL);
    });

    const [[, firstName], [, secondName]] = openSpy.mock.calls;
    expect(secondName).not.toBe(firstName);
    // One sign-in window at a time: the superseded one is closed.
    expect(popup.close).toHaveBeenCalledTimes(1);

    // A late callback from the first attempt's window belongs to neither.
    await post(popup, "https://api.example.test", {
      ...SUCCESS,
      status: "error",
      message: "Late.",
    });
    expect(onCallback).not.toHaveBeenCalled();

    await post(second, "https://api.example.test");
    expect(onCallback).toHaveBeenCalledTimes(1);
    expect(onCallback).toHaveBeenCalledWith({
      connectorId: "c2",
      status: "success",
      message: undefined,
    });
  });
});

describe("useOAuthPopup when the popup closes without a callback", () => {
  let openSpy;
  let popup;
  let onCallback;
  let view;

  const start = (isSignedIn) => {
    view = renderHook(() => useOAuthPopup({ onCallback, isSignedIn }));
    act(() => {
      view.result.current.startSignIn("c1", AUTH_URL);
    });
  };

  beforeEach(() => {
    popup = { closed: false };
    onCallback = vi.fn();
    openSpy = vi.spyOn(window, "open").mockReturnValue(popup);
  });

  afterEach(() => {
    view?.unmount();
    view = undefined;
    openSpy.mockRestore();
  });

  it("reports a sign-in that finished without reaching this window", async () => {
    // A Cross-Origin-Opener-Policy cuts window.opener: the callback page signs
    // the connector in, cannot post, and closes itself.
    const isSignedIn = vi.fn().mockResolvedValue(true);
    start(isSignedIn);

    popup.closed = true;

    await waitFor(() => expect(onCallback).toHaveBeenCalledTimes(1), {
      timeout: 3000,
    });
    expect(isSignedIn).toHaveBeenCalledWith("c1");
    expect(onCallback).toHaveBeenCalledWith({
      connectorId: "c1",
      status: "success",
      message: undefined,
    });
    expect(view.result.current.notice).toBeNull();
  });

  it("says sign-in did not report back when the connector did not sign in", async () => {
    const isSignedIn = vi.fn().mockResolvedValue(false);
    start(isSignedIn);

    popup.closed = true;

    // No url to reopen: the popup may have used its OAuth state by now.
    await waitFor(
      () =>
        expect(view.result.current.notice).toEqual({
          connectorId: "c1",
          reason: "closed",
        }),
      { timeout: 3000 },
    );
    expect(isSignedIn).toHaveBeenCalledWith("c1");
    expect(onCallback).not.toHaveBeenCalled();

    act(() => {
      view.result.current.continueSignIn();
    });
    expect(openSpy).toHaveBeenCalledTimes(1);
  });

  it("says sign-in did not report back when the sign-in check fails", async () => {
    start(vi.fn().mockRejectedValue(new Error("offline")));

    popup.closed = true;

    await waitFor(
      () => expect(view.result.current.notice?.reason).toBe("closed"),
      { timeout: 3000 },
    );
    expect(onCallback).not.toHaveBeenCalled();
  });

  it("continues a blocked attempt with the url already issued", () => {
    openSpy.mockReturnValue(null);
    start(vi.fn());

    expect(view.result.current.notice).toEqual({
      connectorId: "c1",
      authUrl: AUTH_URL,
      reason: "blocked",
    });

    openSpy.mockReturnValue(popup);
    act(() => {
      view.result.current.continueSignIn();
    });
    expect(openSpy).toHaveBeenCalledTimes(2);
    expect(openSpy.mock.calls[1][0]).toBe(AUTH_URL);
    expect(view.result.current.notice).toBeNull();
  });
});

describe("repeatsStoredError", () => {
  it("matches a failed token exchange against the reason stored for it", () => {
    expect(
      repeatsStoredError(
        "Token exchange failed: invalid_grant",
        "invalid_grant",
      ),
    ).toBe(true);
  });

  it("matches the callback's shortened copy of a long stored reason", () => {
    const stored = `invalid_grant: ${"x".repeat(400)}`;
    const posted = `Token exchange failed: ${stored}`.slice(0, 300);
    expect(repeatsStoredError(posted, stored)).toBe(true);
  });

  it("matches the same text", () => {
    expect(
      repeatsStoredError("Consent was denied.", "Consent was denied."),
    ).toBe(true);
  });

  it("keeps a different error, or one with nothing stored", () => {
    expect(
      repeatsStoredError("Consent was denied.", "Connection refused"),
    ).toBe(false);
    expect(repeatsStoredError("Consent was denied.", "")).toBe(false);
    expect(repeatsStoredError("Consent was denied.", undefined)).toBe(false);
  });
});
