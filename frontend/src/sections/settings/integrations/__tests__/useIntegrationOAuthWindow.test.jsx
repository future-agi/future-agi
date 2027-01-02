import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import useIntegrationOAuthWindow, {
  OAUTH_INSTALL_MESSAGE,
  OAUTH_INSTALL_OUTCOME,
  OAUTH_INSTALL_PENDING,
  OAUTH_INSTALL_WINDOW,
  reportOAuthInstallOutcome,
} from "../useIntegrationOAuthWindow";

const mockStartSlackInstall = vi.fn();
const mockStartGitHubInstall = vi.fn();

vi.mock("src/api/integrations", () => ({
  integrationKeys: {
    all: ["integrations"],
  },
  useStartSlackInstall: () => ({ mutate: mockStartSlackInstall }),
  useStartGitHubInstall: () => ({ mutate: mockStartGitHubInstall }),
}));

const channels = new Map();

class FakeBroadcastChannel {
  constructor(name) {
    this.name = name;
    this.onmessage = null;
    if (!channels.has(name)) channels.set(name, new Set());
    channels.get(name).add(this);
  }

  postMessage(data) {
    const peers = channels.get(this.name);
    if (!peers) return;
    for (const peer of peers) {
      if (peer !== this && typeof peer.onmessage === "function") {
        peer.onmessage({ data });
      }
    }
  }

  close() {
    channels.get(this.name)?.delete(this);
  }
}

const makeFakePopup = () => {
  const storage = new Map();
  return {
    closed: false,
    opener: window,
    location: { href: "" },
    sessionStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    focus: vi.fn(),
    close: vi.fn(function close() {
      this.closed = true;
    }),
  };
};

let queryClient;
let refetchSpy;
let openSpy;
let closeSpy;

const wrapper = ({ children }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);
  channels.clear();
  window.localStorage.clear();
  window.sessionStorage.clear();
  mockStartSlackInstall.mockReset();
  mockStartGitHubInstall.mockReset();
  queryClient = new QueryClient();
  queryClient.setQueryData(["capabilities"], {
    data: { display_mode: "cloud" },
  });
  refetchSpy = vi
    .spyOn(queryClient, "refetchQueries")
    .mockResolvedValue(undefined);
  openSpy = vi.spyOn(window, "open");
  closeSpy = vi.spyOn(window, "close").mockImplementation(() => {});
});

afterEach(() => {
  vi.useRealTimers();
  openSpy.mockRestore();
  closeSpy.mockRestore();
  vi.unstubAllGlobals();
  channels.clear();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

describe("useIntegrationOAuthWindow", () => {
  it("rejects a Slack reconnect before opening a window when locked", () => {
    queryClient.setQueryData(["capabilities"], {
      data: { display_mode: "oss", features: { error_feed: { allowed: false } } },
    });
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });
    act(() => result.current.open("slack", { connectionId: "connection" }));
    expect(openSpy).not.toHaveBeenCalled();
    expect(mockStartSlackInstall).not.toHaveBeenCalled();
  });

  it("opens Slack auth in a separate window, refreshes integrations on completion, and closes the popup", () => {
    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartSlackInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { authorization_url: "https://slack.com/oauth/v2" } },
      }),
    );
    const onOutcome = vi.fn();
    const { result } = renderHook(
      () => useIntegrationOAuthWindow({ onOutcome }),
      { wrapper },
    );

    act(() => {
      result.current.open("slack");
    });

    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(popup.location.href).toBe("https://slack.com/oauth/v2");
    expect(result.current.status).toBe("waiting");
    expect(result.current.platform).toBe("slack");

    const popupToken = popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW);
    expect(popupToken).toBeTruthy();

    window.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, popupToken);
    let handled = false;
    act(() => {
      handled = reportOAuthInstallOutcome({
        platform: "slack",
        outcome: "connected",
      });
    });

    expect(handled).toBe(true);
    expect(closeSpy).toHaveBeenCalled();
    expect(refetchSpy).toHaveBeenCalledWith({ queryKey: ["integrations"] });
    expect(result.current.status).toBe("idle");
    expect(onOutcome).toHaveBeenCalledWith(
      expect.objectContaining({
        type: OAUTH_INSTALL_MESSAGE,
        platform: "slack",
        outcome: "connected",
      }),
    );
  });

  it("opens GitHub auth in a separate window and refreshes integrations on completion", () => {
    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartGitHubInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { install_url: "https://github.com/apps/futureagi" } },
      }),
    );
    const onOutcome = vi.fn();
    const { result } = renderHook(
      () => useIntegrationOAuthWindow({ onOutcome }),
      { wrapper },
    );

    act(() => {
      result.current.open("github");
    });

    expect(popup.location.href).toBe("https://github.com/apps/futureagi");
    expect(result.current.status).toBe("waiting");

    const popupToken = popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW);
    window.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, popupToken);
    act(() => {
      reportOAuthInstallOutcome({ platform: "github", outcome: "connected" });
    });

    expect(refetchSpy).toHaveBeenCalledWith({ queryKey: ["integrations"] });
    expect(result.current.status).toBe("idle");
    expect(onOutcome).toHaveBeenCalledWith(
      expect.objectContaining({
        platform: "github",
        outcome: "connected",
      }),
    );
  });

  it("surfaces a clear closed state with retry when the user closes the popup early", async () => {
    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartSlackInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { authorization_url: "https://slack.com/oauth/v2" } },
      }),
    );
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });

    act(() => {
      result.current.open("slack");
    });

    popup.closed = true;
    await act(async () => {
      vi.advanceTimersByTime(800);
      await Promise.resolve();
    });

    expect(result.current.status).toBe("closed");
    expect(refetchSpy).toHaveBeenCalledWith({ queryKey: ["integrations"] });

    const retryPopup = makeFakePopup();
    openSpy.mockReturnValue(retryPopup);
    act(() => {
      result.current.retry();
    });
    expect(openSpy).toHaveBeenCalledTimes(2);
    expect(result.current.status).toBe("waiting");
  });

  it("still takes the window's outcome after closed reads true while it is open", async () => {
    // Cross-Origin-Opener-Policy on the provider or callback response moves the
    // window into a new browsing context group, so the opener's handle reads
    // closed although the window goes on to load the outcome page.
    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartSlackInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { authorization_url: "https://slack.com/oauth/v2" } },
      }),
    );
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });

    act(() => {
      result.current.open("slack");
    });
    const popupToken = popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW);

    popup.closed = true;
    await act(async () => {
      vi.advanceTimersByTime(800);
      await Promise.resolve();
    });
    expect(result.current.status).toBe("closed");
    expect(
      JSON.parse(window.localStorage.getItem(OAUTH_INSTALL_PENDING)).token,
    ).toBe(popupToken);

    window.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, popupToken);
    let handled = false;
    act(() => {
      handled = reportOAuthInstallOutcome({
        platform: "slack",
        outcome: "error",
        message: "Could not connect Slack. Please try again.",
      });
    });

    expect(handled).toBe(true);
    expect(closeSpy).toHaveBeenCalled();
    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe(
      "Could not connect Slack. Please try again.",
    );
    expect(window.localStorage.getItem(OAUTH_INSTALL_PENDING)).toBeNull();
  });

  it.each([
    ["error", "error"],
    ["connected", "idle"],
  ])(
    "keeps the outcome %s when the window closes before the page has drawn it",
    async (outcome, status) => {
      const popup = makeFakePopup();
      openSpy.mockReturnValue(popup);
      const onOutcome = vi.fn();
      const { result } = renderHook(
        () => useIntegrationOAuthWindow({ onOutcome }),
        { wrapper },
      );
      act(() => {
        result.current.open("slack");
      });
      const popupToken = popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW);
      window.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, popupToken);

      // Nothing is drawn before act() ends, so the check for a closed window
      // runs once more for the state before the outcome.
      await act(async () => {
        reportOAuthInstallOutcome({ platform: "slack", outcome });
        popup.closed = true;
        await vi.advanceTimersByTimeAsync(800);
      });

      expect(result.current.status).toBe(status);
      expect(onOutcome).toHaveBeenCalledTimes(outcome === "error" ? 0 : 1);
    },
  );

  it.each([
    ["error", "error"],
    ["connected", "idle"],
  ])(
    "keeps the window's %s outcome when the closed check runs right after it",
    async (outcome, status) => {
      const popup = makeFakePopup();
      openSpy.mockReturnValue(popup);
      const { result } = renderHook(() => useIntegrationOAuthWindow(), {
        wrapper,
      });
      act(() => {
        result.current.open("slack");
      });
      window.sessionStorage.setItem(
        OAUTH_INSTALL_WINDOW,
        popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW),
      );

      // One act: the outcome is not rendered yet when the timer fires.
      await act(async () => {
        reportOAuthInstallOutcome({
          platform: "slack",
          outcome,
          message: "Could not connect Slack. Please try again.",
        });
        popup.closed = true;
        vi.advanceTimersByTime(800);
      });

      expect(result.current.status).toBe(status);
    },
  );

  it("clears the pending window when the closed state is dismissed", async () => {
    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartSlackInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { authorization_url: "https://slack.com/oauth/v2" } },
      }),
    );
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });

    act(() => {
      result.current.open("slack");
    });
    popup.closed = true;
    await act(async () => {
      vi.advanceTimersByTime(800);
      await Promise.resolve();
    });
    expect(result.current.status).toBe("closed");

    act(() => {
      result.current.dismiss();
    });
    expect(result.current.status).toBe("idle");
    expect(window.localStorage.getItem(OAUTH_INSTALL_PENDING)).toBeNull();
  });

  it("surfaces a blocked state when pop-ups are blocked and supports error retry", async () => {
    openSpy.mockReturnValueOnce(null);
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });

    act(() => {
      result.current.open("github");
    });
    expect(result.current.status).toBe("blocked");

    const popup = makeFakePopup();
    openSpy.mockReturnValueOnce(popup);
    mockStartGitHubInstall.mockImplementation((_payload, { onError }) =>
      onError(new Error("GitHub unavailable")),
    );
    act(() => {
      result.current.retry();
    });
    expect(popup.close).toHaveBeenCalled();
    expect(result.current.status).toBe("error");
    expect(result.current.error).toContain("GitHub unavailable");
  });

  it("recovers the error outcome when the popup closes immediately and drops the BroadcastChannel message", async () => {
    vi.stubGlobal("BroadcastChannel", function DroppingBroadcastChannel(name) {
      return { name, onmessage: null, postMessage() {}, close() {} };
    });

    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartSlackInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { authorization_url: "https://slack.com/oauth/v2" } },
      }),
    );
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });

    act(() => {
      result.current.open("slack");
    });
    const popupToken = popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW);

    window.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, popupToken);
    let handled = false;
    act(() => {
      handled = reportOAuthInstallOutcome({
        platform: "slack",
        outcome: "error",
        message: "Could not connect Slack. Please try again.",
      });
    });
    popup.closed = true;

    expect(handled).toBe(true);
    expect(closeSpy).toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(800);
      await Promise.resolve();
    });

    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe(
      "Could not connect Slack. Please try again.",
    );
    expect(window.localStorage.getItem(OAUTH_INSTALL_OUTCOME)).toBeNull();
  });

  it("recovers a late outcome after closed status even if BroadcastChannel drops it", async () => {
    vi.stubGlobal("BroadcastChannel", function DroppingBroadcastChannel(name) {
      return { name, onmessage: null, postMessage() {}, close() {} };
    });

    const popup = makeFakePopup();
    openSpy.mockReturnValue(popup);
    mockStartSlackInstall.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { authorization_url: "https://slack.com/oauth/v2" } },
      }),
    );
    const { result } = renderHook(() => useIntegrationOAuthWindow(), {
      wrapper,
    });

    act(() => {
      result.current.open("slack");
    });
    const popupToken = popup.sessionStorage.getItem(OAUTH_INSTALL_WINDOW);

    popup.closed = true;
    await act(async () => {
      vi.advanceTimersByTime(800);
      await Promise.resolve();
    });
    expect(result.current.status).toBe("closed");

    window.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, popupToken);
    act(() => {
      reportOAuthInstallOutcome({
        platform: "slack",
        outcome: "error",
        message: "Could not connect Slack. Please try again.",
      });
    });

    await act(async () => {
      vi.advanceTimersByTime(800);
      await Promise.resolve();
    });

    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe(
      "Could not connect Slack. Please try again.",
    );
    expect(window.localStorage.getItem(OAUTH_INSTALL_OUTCOME)).toBeNull();
  });
});
