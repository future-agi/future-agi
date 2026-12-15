import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";

// The real styled notistack content needs a provider; a plain element that
// keeps className is enough to check what the toast root carries.
vi.mock("../styles", async () => {
  const { forwardRef } = await import("react");
  return {
    SNACKBAR_AUTO_HIDE_MS: 4000,
    EXIT_TRANSITION_MS: 200,
    StyledNotistack: forwardRef(function StyledNotistack(
      { message, className },
      ref,
    ) {
      return (
        <div ref={ref} data-testid="toast" className={className}>
          {message}
        </div>
      );
    }),
  };
});

import ClampedContent from "../ClampedContent";

const MESSAGE = "If an account matches person@example.test, a link was sent.";

const renderAt = (path, props = {}) => {
  window.history.pushState({}, "", path);
  return render(<ClampedContent message={MESSAGE} {...props} />);
};

describe("toast masking in session replay", () => {
  afterEach(() => {
    window.history.pushState({}, "", "/");
  });

  it.each([
    "/auth/jwt/forget-password",
    "/auth/jwt/login",
    "/auth/jwt/register",
    "/shared/example",
  ])("masks toast text raised on %s", (path) => {
    renderAt(path);
    expect(screen.getByTestId("toast")).toHaveClass(AUTH_REPLAY_MASK_CLASS);
    expect(screen.getByTestId("toast")).toHaveTextContent(MESSAGE);
  });

  it("leaves toasts on other pages unmasked", () => {
    renderAt("/dashboard/develop");
    expect(screen.getByTestId("toast")).not.toHaveClass(
      AUTH_REPLAY_MASK_CLASS,
    );
  });

  it("keeps a class passed by the caller", () => {
    renderAt("/auth/jwt/login", { className: "caller-class" });
    const toast = screen.getByTestId("toast");
    expect(toast).toHaveClass("caller-class");
    expect(toast).toHaveClass(AUTH_REPLAY_MASK_CLASS);
  });

  it("keeps its mask after the route changes while it is shown", () => {
    const { rerender } = renderAt("/auth/jwt/forget-password");
    window.history.pushState({}, "", "/dashboard/develop");
    rerender(<ClampedContent message={MESSAGE} />);
    expect(screen.getByTestId("toast")).toHaveClass(AUTH_REPLAY_MASK_CLASS);
  });
});
