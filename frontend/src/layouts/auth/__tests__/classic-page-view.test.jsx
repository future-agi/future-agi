import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const MARK = "SYNTHETIC-LINK-CODE-6b21";

const mocks = vi.hoisted(() => {
  return {
    posthog: { capture: vi.fn() },
  };
});

vi.mock("src/utils/PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  trackPostHogEvent: mocks.posthog.capture,
}));

import AuthClassicLayout from "../classic";

const renderAt = (path) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <AuthClassicLayout>
        <div />
      </AuthClassicLayout>
    </MemoryRouter>,
  );

const TOKEN_PAGES = [
  [`/auth/jwt/verify/user-1/${MARK}`, "/auth/jwt/verify/:uuid/:token"],
  [
    `/auth/jwt/invitation/accept/user-1/${MARK}`,
    "/auth/jwt/invitation/accept/:uuid/:token",
  ],
];

describe("auth layout page view", () => {
  beforeEach(() => {
    mocks.posthog.capture.mockClear();
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it.each(TOKEN_PAGES)("sends no page view from %s", (path) => {
    // In the app the address bar shows the same link the router renders.
    window.history.replaceState({}, "", path);

    renderAt(path);

    expect(mocks.mixpanel.track).not.toHaveBeenCalled();
  });

  it.each(TOKEN_PAGES)(
    "reports %s by its route pattern, never the link code",
    (path, pattern) => {
      renderAt(path);

      expect(mocks.mixpanel.track).toHaveBeenCalledTimes(1);
      const reported = mocks.mixpanel.track.mock.calls[0][1].path;
      // The layout sends the route pattern; the final credential scrub may
      // still replace its last segment.
      expect(reported.startsWith(pattern.replace(/:token$/, ""))).toBe(true);
      expect(reported).not.toContain("user-1");
      expect(JSON.stringify(mocks.mixpanel.track.mock.calls)).not.toContain(
        MARK,
      );
    },
  );

  it("reports other auth paths as they are", () => {
    renderAt("/auth/jwt/login");

    expect(mocks.posthog.capture.mock.calls[0][1]).toEqual(
      expect.objectContaining({ path: "/auth/jwt/login" }),
    );
  });
});
