import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { useOAuthPopup } from "../useOAuthPopup";

// An API configured as http://, as when the backend sits behind a TLS proxy
// and the browser lands on the https:// address of the same host.
vi.mock("src/config-global", () => ({ HOST_API: "http://api.example.test" }));

const SUCCESS = { type: "falcon_oauth_callback", status: "success" };

const post = async (source, origin) => {
  const event = new MessageEvent("message", { data: SUCCESS, origin });
  Object.defineProperty(event, "source", { value: source });
  await act(async () => {
    window.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

describe("useOAuthPopup callback checks with an http API host", () => {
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
      view.result.current.startSignIn(
        "c1",
        "https://auth.example.test/authorize?x=1",
      );
    });
  });

  afterEach(() => {
    view.unmount();
    openSpy.mockRestore();
  });

  it("accepts the https origin of the API's host", async () => {
    await post(popup, "https://api.example.test");
    expect(onCallback).toHaveBeenCalledTimes(1);
  });

  it("accepts the API's exact http origin", async () => {
    await post(popup, "http://api.example.test");
    expect(onCallback).toHaveBeenCalledTimes(1);
  });

  it("ignores an https origin on another host", async () => {
    await post(popup, "https://auth.attacker.test");
    expect(onCallback).not.toHaveBeenCalled();
  });

  it("ignores an http origin on another host", async () => {
    await post(popup, "http://auth.attacker.test");
    expect(onCallback).not.toHaveBeenCalled();
  });
});
