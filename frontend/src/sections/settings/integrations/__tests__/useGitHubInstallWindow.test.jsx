import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "src/utils/test-utils";
import useGitHubInstallWindow, {
  GITHUB_INSTALL_MESSAGE,
  reportToOpener,
} from "../useGitHubInstallWindow";

const mockStartInstall = vi.fn();

vi.mock("src/api/integrations", () => ({
  integrationKeys: { all: ["integrations"] },
  useStartGitHubInstall: () => ({ mutate: mockStartInstall }),
}));

const wrapper = ({ children }) => (
  <QueryClientProvider client={new QueryClient()}>
    {children}
  </QueryClientProvider>
);

const fromGitHubWindow = (data) =>
  act(() => {
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: { type: GITHUB_INSTALL_MESSAGE, ...data },
      }),
    );
  });

let popup;
let open;

beforeEach(() => {
  mockStartInstall.mockReset();
  popup = { location: {}, closed: false, close: vi.fn(), focus: vi.fn() };
  open = vi.spyOn(window, "open").mockReturnValue(popup);
});

afterEach(() => {
  open.mockRestore();
  vi.useRealTimers();
});

describe("useGitHubInstallWindow", () => {
  it("opens the window on the click, then points it at GitHub", () => {
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });

    act(() => result.current.open());
    expect(open).toHaveBeenCalledWith(
      "",
      "futureagi-github-install",
      expect.stringContaining("popup"),
    );
    expect(result.current.status).toBe("waiting");

    act(() =>
      mockStartInstall.mock.lastCall[1].onSuccess({
        data: { result: { install_url: "https://github.com/apps/x/new" } },
      }),
    );
    expect(popup.location.href).toBe("https://github.com/apps/x/new");
  });

  it("says the window was blocked without starting an install", () => {
    open.mockReturnValue(null);
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });

    act(() => result.current.open());

    expect(result.current.status).toBe("blocked");
    expect(mockStartInstall).not.toHaveBeenCalled();
  });

  it("closes the window and says why when the install can't start", () => {
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });

    act(() => result.current.open());
    act(() =>
      mockStartInstall.mock.lastCall[1].onError({
        response: { data: { message: "Workspace write access is required." } },
      }),
    );

    expect(popup.close).toHaveBeenCalled();
    expect(result.current.status).toBe("error");
    expect(result.current.error).toBeTruthy();
  });

  it("finishes with the outcome the GitHub window reports", () => {
    const onFinished = vi.fn();
    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      { wrapper },
    );
    act(() => result.current.open());

    fromGitHubWindow({ outcome: "requested" });

    expect(onFinished).toHaveBeenCalledWith("requested");
    expect(result.current.status).toBe("idle");
  });

  it("shows the reason the GitHub window reports for a failed install", () => {
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });
    act(() => result.current.open());

    fromGitHubWindow({
      outcome: "error",
      message: "This GitHub installation was started by another user.",
    });

    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe(
      "This GitHub installation was started by another user.",
    );
  });

  it("ignores messages from another site", () => {
    const onFinished = vi.fn();
    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      { wrapper },
    );
    act(() => result.current.open());

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "https://evil.example",
          data: { type: GITHUB_INSTALL_MESSAGE, outcome: "connected" },
        }),
      );
    });

    expect(onFinished).not.toHaveBeenCalled();
    expect(result.current.status).toBe("waiting");
  });

  it("says nothing changed when the window is closed before it finishes", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });
    act(() => result.current.open());

    popup.closed = true;
    act(() => vi.advanceTimersByTime(1000));

    expect(result.current.status).toBe("closed");
  });
});

describe("reportToOpener", () => {
  it("leaves a page that no install window opened alone", () => {
    expect(reportToOpener({ outcome: "connected" })).toBe(false);
  });
});
