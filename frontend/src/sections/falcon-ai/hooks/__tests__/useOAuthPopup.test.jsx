import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { useOAuthPopup } from "../useOAuthPopup";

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
});
