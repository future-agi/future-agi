import { afterEach, describe, it, expect, vi } from "vitest";
import { logger } from "src/utils/logger";
import { fireEvent, render, screen } from "src/utils/test-utils";

import WorkspaceErrorBoundary from "../WorkspaceErrorBoundary";

const RELOAD_KEY = "chunk_reload_attempted";

const Boom = () => {
  throw new Error("kaboom");
};

describe("WorkspaceErrorBoundary", () => {
  const originalLocation = Object.getOwnPropertyDescriptor(window, "location");

  afterEach(() => {
    vi.unstubAllGlobals();
    if (originalLocation) {
      Object.defineProperty(window, "location", originalLocation);
    }
    vi.restoreAllMocks();
  });

  it("renders children when nothing throws", () => {
    render(
      <WorkspaceErrorBoundary>
        <div>workspace ok</div>
      </WorkspaceErrorBoundary>,
    );
    expect(screen.getByText("workspace ok")).toBeInTheDocument();
  });

  it("catches a render error and shows a recoverable fallback instead of blanking", () => {
    // React logs caught render errors to console.error; silence it for the assertion.
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <WorkspaceErrorBoundary>
        <Boom />
      </WorkspaceErrorBoundary>,
    );
    expect(screen.getByText(/couldn.t be displayed/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Back to environments" })).toBeInTheDocument();
    spy.mockRestore();
  });

  it("reports the error with where it happened", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const report = vi.spyOn(logger, "error").mockImplementation(() => {});
    render(
      <WorkspaceErrorBoundary>
        <Boom />
      </WorkspaceErrorBoundary>,
    );
    expect(report).toHaveBeenCalledWith(
      "Environment workspace render failed",
      expect.objectContaining({ message: "kaboom" }),
      { componentStack: expect.stringContaining("Boom") },
    );
  });

  it("clears chunk_reload_attempted from sessionStorage before reloading", () => {
    const store = {
      [RELOAD_KEY]: JSON.stringify({ scope: "app|/simulate", attemptedAt: 1 }),
    };
    vi.stubGlobal("sessionStorage", {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => {
        store[k] = String(v);
      },
      removeItem: (k) => {
        delete store[k];
      },
    });

    let keyDuringReload;
    const reloadMock = vi.fn(() => {
      keyDuringReload = sessionStorage.getItem(RELOAD_KEY);
    });
    Object.defineProperty(window, "location", {
      value: { reload: reloadMock },
      writable: true,
      configurable: true,
    });

    vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <WorkspaceErrorBoundary>
        <Boom />
      </WorkspaceErrorBoundary>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Reload" }));

    expect(reloadMock).toHaveBeenCalledTimes(1);
    expect(keyDuringReload).toBeNull();
    expect(sessionStorage.getItem(RELOAD_KEY)).toBeNull();
  });
});
