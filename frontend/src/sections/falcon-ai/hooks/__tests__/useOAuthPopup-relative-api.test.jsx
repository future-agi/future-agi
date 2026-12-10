import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { useOAuthPopup } from "../useOAuthPopup";

// An API served from the page's own host: HOST_API is empty (relative), so it
// resolves to window.location.
vi.mock("src/config-global", () => ({ HOST_API: "" }));

const SUCCESS = { type: "falcon_oauth_callback", status: "success" };

const post = async (source, origin) => {
  const event = new MessageEvent("message", { data: SUCCESS, origin });
  Object.defineProperty(event, "source", { value: source });
  await act(async () => {
    window.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

describe("useOAuthPopup callback checks with a relative API host", () => {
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

  it("accepts the popup's message from the page's own origin", async () => {
    await post(popup, window.location.origin);
    expect(onCallback).toHaveBeenCalledTimes(1);
  });

  it("still ignores another host", async () => {
    await post(popup, "https://auth.attacker.test");
    expect(onCallback).not.toHaveBeenCalled();
  });
});
