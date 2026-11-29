// The app does not use the PostHog Conversations widget. That extension sends
// the raw page URL (window.location.href) outside the before_send hook, so it
// is turned off in the init config.
import { describe, expect, it, vi } from "vitest";

vi.hoisted(() => {
  vi.stubEnv("VITE_POSTHOG_KEY", "phc_synthetic_project_key");
  vi.stubEnv("VITE_POSTHOG_HOST", "https://posthog.example.test");
  vi.stubEnv("VITE_ENVIRONMENT", "production");

  // No request leaves the test: fetch and XMLHttpRequest answer with success.
  globalThis.fetch = (async () => ({
    status: 200,
    text: async () => "{}",
  })) as unknown as typeof fetch;
  class SilentXMLHttpRequest {
    readyState = 0;
    status = 0;
    responseText = "";
    withCredentials = false;
    onreadystatechange: (() => void) | null = null;
    open() {}
    setRequestHeader() {}
    send() {
      this.readyState = 4;
      this.status = 200;
      this.responseText = "{}";
      setTimeout(() => this.onreadystatechange?.(), 0);
    }
    abort() {}
  }
  window.XMLHttpRequest =
    SilentXMLHttpRequest as unknown as typeof XMLHttpRequest;
});

import { initPostHog, posthog } from "../posthog";

describe("PostHog init config", () => {
  it("turns off the Conversations widget", () => {
    const init = vi.spyOn(posthog, "init");

    initPostHog();

    expect(init).toHaveBeenCalledTimes(1);
    expect(init.mock.calls[0][1]).toMatchObject({
      disable_conversations: true,
    });
    expect(posthog.config.disable_conversations).toBe(true);
  });
});
