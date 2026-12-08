import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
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

describe("auth layout page view", () => {
  beforeEach(() => {
    mocks.posthog.capture.mockClear();
  });

  it.each([
    [`/auth/jwt/verify/user-1/${MARK}`, "/auth/jwt/verify/:uuid/:token"],
    [
      `/auth/jwt/invitation/accept/user-1/${MARK}`,
      "/auth/jwt/invitation/accept/:uuid/:token",
    ],
  ])("reports the route pattern for %s", (path, pattern) => {
    renderAt(path);

    expect(mocks.posthog.capture).toHaveBeenCalledTimes(1);
    expect(mocks.posthog.capture.mock.calls[0][1]).toEqual(
      expect.objectContaining({ path: pattern }),
    );
    expect(JSON.stringify(mocks.posthog.capture.mock.calls)).not.toContain(MARK);
  });

  it("reports other auth paths as they are", () => {
    renderAt("/auth/jwt/login");

    expect(mocks.posthog.capture.mock.calls[0][1]).toEqual(
      expect.objectContaining({ path: "/auth/jwt/login" }),
    );
  });
});
