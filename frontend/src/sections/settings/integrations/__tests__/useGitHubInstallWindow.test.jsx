import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "src/utils/test-utils";
import useGitHubInstallWindow, {
  GITHUB_INSTALL_CHANNEL,
  GITHUB_INSTALL_MESSAGE,
  GITHUB_INSTALL_PENDING,
  GITHUB_INSTALL_WINDOW,
  GITHUB_INSTALL_WINDOW_NAME,
  reportInstallOutcome,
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

const channels = new Set();

class FakeChannel {
  constructor(name) {
    this.name = name;
    this.onmessage = null;
    channels.add(this);
  }

  postMessage(data) {
    channels.forEach((other) => {
      if (other !== this && other.name === this.name) {
        other.onmessage?.({ data });
      }
    });
  }

  close() {
    channels.delete(this);
  }
}

const pendingToken = () =>
  JSON.parse(window.localStorage.getItem(GITHUB_INSTALL_PENDING)).token;

const fromGitHubWindow = (data) =>
  act(() => {
    const channel = new FakeChannel(GITHUB_INSTALL_CHANNEL);
    channel.postMessage({
      type: GITHUB_INSTALL_MESSAGE,
      token: pendingToken(),
      ...data,
    });
    channel.close();
  });

const makeStorage = () => {
  const store = new Map();
  return {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => {
      store.set(key, String(value));
    },
    removeItem: (key) => {
      store.delete(key);
    },
    clear: () => {
      store.clear();
    },
  };
};

const makePopup = () => ({
  location: {},
  closed: false,
  opener: window,
  sessionStorage: makeStorage(),
  close: vi.fn(),
  focus: vi.fn(),
});

let popup;
let open;

beforeEach(() => {
  vi.stubGlobal("BroadcastChannel", FakeChannel);
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.name = "";
  mockStartInstall.mockReset();
  popup = makePopup();
  open = vi.spyOn(window, "open").mockReturnValue(popup);
});

afterEach(() => {
  open.mockRestore();
  window.name = "";
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  channels.clear();
});

describe("useGitHubInstallWindow", () => {
  it("opens the window on the click, then points it at GitHub", () => {
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });

    act(() => result.current.open());
    expect(open).toHaveBeenCalledWith(
      "",
      `${GITHUB_INSTALL_WINDOW_NAME}-${pendingToken()}`,
      expect.stringContaining("popup"),
    );
    expect(popup.opener).toBeNull();
    expect(popup.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBe(
      pendingToken(),
    );
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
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

  it("ignores an outcome meant for another install", () => {
    const onFinished = vi.fn();
    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      { wrapper },
    );
    act(() => result.current.open());

    act(() => {
      const channel = new FakeChannel(GITHUB_INSTALL_CHANNEL);
      channel.postMessage({
        type: GITHUB_INSTALL_MESSAGE,
        token: "another-install",
        outcome: "connected",
      });
      channel.close();
    });

    expect(onFinished).not.toHaveBeenCalled();
    expect(result.current.status).toBe("waiting");
  });

  it("refreshes the connections when another tab's install finishes", () => {
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    const { result } = renderHook(() => useGitHubInstallWindow(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });

    act(() => {
      const channel = new FakeChannel(GITHUB_INSTALL_CHANNEL);
      channel.postMessage({
        type: GITHUB_INSTALL_MESSAGE,
        token: "another-tab",
        outcome: "connected",
      });
      channel.close();
    });

    expect(refetch).toHaveBeenCalledWith({ queryKey: ["integrations"] });
    expect(result.current.status).toBe("idle");
  });

  it("hears the outcome from a GitHub window whose opener and name were cleared", () => {
    const onFinished = vi.fn();
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    const received = [];
    const listener = new FakeChannel(GITHUB_INSTALL_CHANNEL);
    listener.onmessage = (event) => received.push(event.data);
    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      { wrapper },
    );
    act(() => result.current.open());
    const installToken = popup.sessionStorage.getItem(GITHUB_INSTALL_WINDOW);
    expect(installToken).toBe(pendingToken());
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
    expect(popup.opener).toBeNull();

    // Simulate returning in the install window after cross-origin navigation
    // cleared window.name while preserving the popup's sessionStorage.
    window.name = "";
    window.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, installToken);
    expect(window.name).toBe("");

    let reported;
    act(() => {
      reported = reportInstallOutcome({ outcome: "connected" });
    });

    expect(reported).toBe(true);
    expect(close).toHaveBeenCalled();
    expect(onFinished).toHaveBeenCalledWith("connected");
    expect(result.current.status).toBe("idle");
    expect(window.localStorage.getItem(GITHUB_INSTALL_PENDING)).toBeNull();
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
    expect(received).toEqual([
      {
        type: GITHUB_INSTALL_MESSAGE,
        token: installToken,
        outcome: "connected",
      },
    ]);
    listener.close();
    close.mockRestore();
  });

  it("opens a fresh window when the last one is still on a GitHub page", () => {
    const onFinished = vi.fn();
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    const named = new Map();
    open.mockImplementation((url, name) => {
      const existing = named.get(name);
      if (existing && !existing.closed) return existing;
      const win = makePopup();
      named.set(name, win);
      return win;
    });
    const earlier = renderHook(() => useGitHubInstallWindow(), { wrapper });
    act(() => earlier.result.current.open());
    const onGitHub = open.mock.results[0].value;
    Object.defineProperty(onGitHub, "sessionStorage", {
      get: () => {
        throw new DOMException(
          "Blocked a cross-origin frame.",
          "SecurityError",
        );
      },
    });
    earlier.unmount();

    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      { wrapper },
    );
    act(() => result.current.open());
    act(() =>
      mockStartInstall.mock.lastCall[1].onSuccess({
        data: { result: { install_url: "https://github.com/apps/x/new" } },
      }),
    );
    const fresh = open.mock.results[1].value;
    expect(onGitHub.location.href).toBeUndefined();
    expect(fresh.location.href).toBe("https://github.com/apps/x/new");
    const installToken = fresh.sessionStorage.getItem(GITHUB_INSTALL_WINDOW);
    expect(installToken).toBe(pendingToken());

    window.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, installToken);
    let reported;
    act(() => {
      reported = reportInstallOutcome({ outcome: "connected" });
    });

    expect(reported).toBe(true);
    expect(close).toHaveBeenCalled();
    expect(onFinished).toHaveBeenCalledWith("connected");
    expect(result.current.status).toBe("idle");
    close.mockRestore();
  });

  it("checks the connection again when the window reads as closed", async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useGitHubInstallWindow(), { wrapper });
    act(() => result.current.open());

    popup.closed = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(result.current.status).toBe("closed");
  });

  it.each([
    ["error", "error"],
    ["connected", "idle"],
  ])(
    "keeps the outcome %s when the window closes before the page has drawn it",
    async (outcome, status) => {
      vi.useFakeTimers();
      const { result } = renderHook(() => useGitHubInstallWindow(), {
        wrapper,
      });
      act(() => result.current.open());

      // Nothing is drawn before act() ends, so the check for a closed window
      // runs once more for the state before the outcome.
      await act(async () => {
        fromGitHubWindow({ outcome });
        popup.closed = true;
        await vi.advanceTimersByTimeAsync(1000);
      });

      expect(result.current.status).toBe(status);
    },
  );

  it("still takes the outcome after the window read as closed", async () => {
    vi.useFakeTimers();
    const onFinished = vi.fn();
    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      { wrapper },
    );
    act(() => result.current.open());
    popup.closed = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });

    fromGitHubWindow({ outcome: "connected" });

    expect(onFinished).toHaveBeenCalledWith("connected");
    expect(result.current.status).toBe("idle");
  });

  it.each([
    ["error", "error"],
    ["connected", "idle"],
  ])(
    "keeps the window's %s outcome when the closed check runs right after it",
    async (outcome, status) => {
      vi.useFakeTimers();
      const { result } = renderHook(() => useGitHubInstallWindow(), {
        wrapper,
      });
      act(() => result.current.open());

      // One act: the outcome is not rendered yet when the timer fires.
      await act(async () => {
        fromGitHubWindow({ outcome });
        popup.closed = true;
        await vi.advanceTimersByTimeAsync(1000);
      });

      expect(result.current.status).toBe(status);
    },
  );

  it("leaves another tab's pending install alone when it unmounts", () => {
    const { result, unmount } = renderHook(() => useGitHubInstallWindow(), {
      wrapper,
    });
    act(() => result.current.open());
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "other-tab", at: Date.now() }),
    );

    unmount();

    expect(pendingToken()).toBe("other-tab");
  });
});

describe("reportInstallOutcome", () => {
  it("leaves a page that no install window opened alone", () => {
    const close = vi.spyOn(window, "close").mockImplementation(() => {});

    expect(reportInstallOutcome({ outcome: "connected" })).toBe(false);
    expect(close).not.toHaveBeenCalled();
    close.mockRestore();
  });

  it("leaves a page alone when the pending install is stale", () => {
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    window.name = "";
    window.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, "old");
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "old", at: Date.now() - 31 * 60 * 1000 }),
    );

    expect(reportInstallOutcome({ outcome: "connected" })).toBe(false);
    expect(close).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
    close.mockRestore();
  });

  it("reports the outcome and closes the install popup when pending with an empty window name", () => {
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    const received = [];
    const listener = new FakeChannel(GITHUB_INSTALL_CHANNEL);
    listener.onmessage = (event) => received.push(event.data);
    window.name = "";
    window.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, "popup-token");
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "popup-token", at: Date.now() }),
    );

    expect(reportInstallOutcome({ outcome: "connected" })).toBe(true);
    expect(close).toHaveBeenCalled();
    expect(window.localStorage.getItem(GITHUB_INSTALL_PENDING)).toBeNull();
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
    expect(received).toEqual([
      {
        type: GITHUB_INSTALL_MESSAGE,
        token: "popup-token",
        outcome: "connected",
      },
    ]);
    listener.close();
    close.mockRestore();
  });

  it("leaves a newer tab's pending install alone when an older popup returns", () => {
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    const received = [];
    const listener = new FakeChannel(GITHUB_INSTALL_CHANNEL);
    listener.onmessage = (event) => received.push(event.data);
    window.name = "";
    window.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, "older-popup");
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "newer-tab", at: Date.now() }),
    );

    expect(reportInstallOutcome({ outcome: "connected" })).toBe(false);
    expect(close).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
    expect(pendingToken()).toBe("newer-tab");
    expect(received).toEqual([
      {
        type: GITHUB_INSTALL_MESSAGE,
        outcome: "connected",
      },
    ]);
    listener.close();
    close.mockRestore();
  });

  it("refreshes open Connect tabs without closing an ordinary tab after an abandoned popup", () => {
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    const received = [];
    const listener = new FakeChannel(GITHUB_INSTALL_CHANNEL);
    listener.onmessage = (event) => received.push(event.data);
    const onFinished = vi.fn();
    const client = new QueryClient();
    const refetch = vi.spyOn(client, "refetchQueries");
    const { result } = renderHook(
      () => useGitHubInstallWindow({ onFinished }),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    act(() => result.current.open());
    const abandonedToken = pendingToken();
    window.name = "";
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();

    let reported;
    act(() => {
      reported = reportInstallOutcome({ outcome: "connected" });
    });

    expect(reported).toBe(false);
    expect(close).not.toHaveBeenCalled();
    expect(pendingToken()).toBe(abandonedToken);
    expect(refetch).toHaveBeenCalledWith({ queryKey: ["integrations"] });
    expect(onFinished).not.toHaveBeenCalled();
    expect(result.current.status).toBe("waiting");
    expect(received).toEqual([
      {
        type: GITHUB_INSTALL_MESSAGE,
        outcome: "connected",
      },
    ]);
    listener.close();
    close.mockRestore();
  });
});
