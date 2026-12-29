import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";

import AccessUnavailableAlert from "../AccessUnavailableState";
import { resolveAccessPermissionState } from "../accessUnavailableModel";

describe("Dataset access unavailable permission state (fail-closed, compatible with #8841 hooks)", () => {
  it("fails closed to 'unavailable' when #8841 useDatasetAccess reports unavailable or missing perms", () => {
    expect(
      resolveAccessPermissionState({
        status: "unavailable",
        unavailable: true,
        isLoading: false,
        can: { view: false, download: false, edit: false, run: false, manage: false },
        view: null,
      }),
    ).toBe("unavailable");

    expect(resolveAccessPermissionState(null)).toBe("loading");
    expect(
      resolveAccessPermissionState({
        status: "loading",
        unavailable: false,
        isLoading: true,
        can: { view: false },
        view: null,
      }),
    ).toBe("loading");
  });

  it("distinguishes explicit denied vs granted only when #8841 useDatasetAccess is ready", () => {
    expect(
      resolveAccessPermissionState(
        {
          status: "ready",
          unavailable: false,
          isLoading: false,
          can: { view: false, edit: false },
          view: { me: { perms: { view: false, edit: false } } },
        },
        "view",
      ),
    ).toBe("denied");

    expect(
      resolveAccessPermissionState(
        {
          status: "ready",
          unavailable: false,
          isLoading: false,
          can: { view: true, edit: false },
          view: { me: { perms: { view: true, edit: false } } },
        },
        "view",
      ),
    ).toBe("granted");
  });

  it("renders an explicit unavailable Alert notice instead of returning null", () => {
    render(<AccessUnavailableAlert />);
    const notice = screen.getByTestId("access-section-unavailable");
    expect(notice).toBeTruthy();
    expect(notice.textContent).toMatch(/unavailable/i);
  });
});
