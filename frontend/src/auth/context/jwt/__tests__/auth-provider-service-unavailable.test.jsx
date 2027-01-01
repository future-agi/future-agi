import React, { useContext } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthGuard, GuestGuard } from "src/auth/guard";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";

const axios = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  defaults: { headers: { common: {} } },
}));

vi.mock("src/utils/axios", () => ({
  default: axios,
  endpoints: {
    auth: {
      me: "/accounts/user-info/",
      logout: "/accounts/logout/",
      register: "/accounts/register/",
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "Org",
    currentOrganizationDisplayName: "Org",
    isReady: true,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
  usePostLoginPath: () => "/dashboard/develop",
}));

const TOKEN = "synthetic-access";
const USER = {
  id: "user-1",
  email: "user@example.com",
  organization: { id: "org-1", name: "Org", display_name: "Org" },
  organization_role: "Owner",
  onboarding_completed: true,
};
const UNAVAILABLE_TITLE = "Server temporarily unavailable";
const TOO_MANY_TITLE = "Too many requests";
const SECOND = 1000;

const unavailable = (statusCode = 503) => ({
  status: false,
  detail: "Service temporarily unavailable",
  statusCode,
});

let auth;
function Capture() {
  auth = useContext(AuthContext);
  return <p data-testid="route">{useLocation().pathname}</p>;
}

function open({ Guard = AuthGuard } = {}) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AuthProvider>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <Capture />
          <Guard>
            <p>The page</p>
          </Guard>
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>,
  );
}

const pass = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
const asked = () => axios.get.mock.calls.length;
const route = () => screen.getByTestId("route").textContent;

beforeEach(() => {
  vi.useFakeTimers();
  axios.get.mockReset();
  axios.post.mockReset();
  axios.defaults.headers.common = {};
  localStorage.clear();
  sessionStorage.clear();
  localStorage.setItem("accessToken", TOKEN);
  localStorage.setItem("initial-render", "done");
  window.history.replaceState(null, "", "/dashboard/develop");
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  document.getElementById("boot-splash")?.remove();
});

describe("a start-up read answered with 5xx or a network failure", () => {
  it.each([
    ["503 Service Unavailable", unavailable(503)],
    ["502 Bad Gateway", unavailable(502)],
    ["504 Gateway Timeout", unavailable(504)],
    ["500 Internal Server Error", unavailable(500)],
    ["408 Request Timeout", unavailable(408)],
    ["network error", { transportCode: "ERR_NETWORK" }],
    [
      "transient refresh AxiosError",
      { isAxiosError: true, response: { status: 503 } },
    ],
  ])(
    "shows the retry screen on %s, keeps the session, and recovers automatically",
    async (_, error) => {
      vi.spyOn(Math, "random").mockReturnValue(0);
      sessionStorage.setItem("organizationId", "org-1");
      sessionStorage.setItem("workspaceId", "ws-1");
      axios.get
        .mockRejectedValueOnce(error)
        .mockRejectedValueOnce(error)
        .mockResolvedValue({ data: USER });

      open();
      await pass(SECOND);

      expect(
        screen.getByRole("heading", { name: UNAVAILABLE_TITLE }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Retry now" }),
      ).toBeInTheDocument();
      expect(screen.queryByText(TOO_MANY_TITLE)).toBeNull();
      expect(screen.queryByText("The page")).toBeNull();
      expect(route()).toBe("/dashboard/develop");
      expect(localStorage.getItem("accessToken")).toBe(TOKEN);
      expect(sessionStorage.getItem("organizationId")).toBe("org-1");
      expect(sessionStorage.getItem("workspaceId")).toBe("ws-1");
      expect(auth.unauthenticated).toBe(false);
      expect(asked()).toBe(1);

      // First retry after 2s still fails; second retry waits 4s and recovers.
      await pass(SECOND);
      expect(asked()).toBe(2);
      expect(
        screen.getByRole("heading", { name: UNAVAILABLE_TITLE }),
      ).toBeInTheDocument();

      await pass(3 * SECOND);
      expect(asked()).toBe(2);
      await pass(SECOND);
      expect(asked()).toBe(3);
      expect(screen.getByText("The page")).toBeInTheDocument();
      expect(screen.queryByText(UNAVAILABLE_TITLE)).toBeNull();

      // No lingering retry timer after recovery.
      await pass(120 * SECOND);
      expect(asked()).toBe(3);
    },
  );

  it("removes #boot-splash so the retry notice is visible on first load", async () => {
    const splash = document.createElement("div");
    splash.id = "boot-splash";
    document.body.append(splash);
    axios.get.mockRejectedValue(unavailable(503));

    open();
    await pass(SECOND);
    await pass(SECOND);

    expect(
      screen.getByRole("heading", { name: UNAVAILABLE_TITLE }),
    ).toBeInTheDocument();
    expect(document.getElementById("boot-splash")).toBeNull();
  });

  it("applies bounded exponential backoff capped at 30 seconds", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    axios.get.mockRejectedValue(unavailable(503));

    open();
    await pass(0);
    expect(asked()).toBe(1);

    // Expected delays with random=0: 2s, 4s, 8s, 16s, 30s, 30s.
    for (const [step, delaySec] of [
      [2, 2],
      [3, 4],
      [4, 8],
      [5, 16],
      [6, 30],
      [7, 30],
    ]) {
      await pass((delaySec - 1) * SECOND);
      expect(asked()).toBe(step - 1);
      await pass(SECOND);
      expect(asked()).toBe(step);
    }
    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
  });

  it("lets the user click Retry now to recover immediately without flashing splash", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    let resolveRetry;
    axios.get
      .mockRejectedValueOnce(unavailable(503))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );

    open();
    await pass(SECOND);
    expect(asked()).toBe(1);

    const retryButton = screen.getByRole("button", { name: "Retry now" });
    fireEvent.click(retryButton);
    await pass(0);

    expect(asked()).toBe(2);
    expect(
      screen.getByRole("heading", { name: UNAVAILABLE_TITLE }),
    ).toBeInTheDocument();
    const retryingButton = screen.getByRole("button", { name: "Retrying…" });
    expect(retryingButton).toBeDisabled();

    // A second click while in flight sends no duplicate request.
    fireEvent.click(retryingButton);
    await pass(0);
    expect(asked()).toBe(2);

    await act(async () => {
      resolveRetry({ data: USER });
    });
    expect(screen.getByText("The page")).toBeInTheDocument();
    expect(screen.queryByText(UNAVAILABLE_TITLE)).toBeNull();

    // The cancelled automatic timer does not fire later.
    await pass(60 * SECOND);
    expect(asked()).toBe(2);
  });

  it("waits until a hidden tab becomes visible before retrying", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    const visibility = vi
      .spyOn(document, "visibilityState", "get")
      .mockReturnValue("hidden");
    axios.get
      .mockRejectedValueOnce(unavailable(503))
      .mockResolvedValue({ data: USER });

    open();
    await pass(60 * SECOND);
    expect(asked()).toBe(1);

    visibility.mockReturnValue("visible");
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await pass(0);

    expect(asked()).toBe(2);
    expect(screen.getByText("The page")).toBeInTheDocument();
  });

  it.each([
    ["401", { statusCode: 401 }],
    ["403 without config", { statusCode: 403 }],
    [
      "permission_denied 403 without config",
      {
        status: false,
        type: "permission_error",
        code: "permission_denied",
        detail: "Forbidden",
        statusCode: 403,
        transportCode: "ERR_BAD_REQUEST",
      },
    ],
  ])(
    "clears the token and redirects to login if a retry after 503 answers %s",
    async (_, refusal) => {
      vi.spyOn(Math, "random").mockReturnValue(0);
      sessionStorage.setItem(SS_KEY_USER_ID, "user-1");
      axios.get
        .mockRejectedValueOnce(unavailable(503))
        .mockRejectedValueOnce(refusal);

      open();
      await pass(SECOND);
      expect(
        screen.getByRole("heading", { name: UNAVAILABLE_TITLE }),
      ).toBeInTheDocument();
      expect(localStorage.getItem("accessToken")).toBe(TOKEN);

      await pass(SECOND);
      expect(asked()).toBe(2);
      expect(localStorage.getItem("accessToken")).toBeNull();
      expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
      expect(route()).toBe("/auth/jwt/login");
      expect(screen.queryByText(UNAVAILABLE_TITLE)).toBeNull();

      await pass(60 * SECOND);
      expect(asked()).toBe(2);
    },
  );

  it("cancels pending retries on unmount and logout", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    axios.get.mockRejectedValue(unavailable(503));
    axios.post.mockResolvedValue({});

    const view = open();
    await pass(SECOND);
    expect(asked()).toBe(1);
    view.unmount();
    await pass(60 * SECOND);
    expect(asked()).toBe(1);

    open();
    await pass(SECOND);
    expect(asked()).toBe(2);
    await act(() => auth.logout());
    await pass(60 * SECOND);
    expect(asked()).toBe(2);
    expect(auth.unauthenticated).toBe(true);
    expect(route()).toBe("/auth/jwt/login");
  });

  it("keeps GuestGuard pages usable during 503 and authenticates on recovery", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    axios.get
      .mockRejectedValueOnce(unavailable(503))
      .mockResolvedValue({ data: USER });
    window.history.replaceState(null, "", "/auth/jwt/login");

    open({ Guard: GuestGuard });
    await pass(SECOND);

    expect(screen.getByText("The page")).toBeInTheDocument();
    expect(screen.queryByText(UNAVAILABLE_TITLE)).toBeNull();

    await pass(SECOND);
    expect(auth.authenticated).toBe(true);
  });

  it.each([
    ["initial 401", { statusCode: 401 }],
    [
      "initial raw AxiosError 401",
      { isAxiosError: true, response: { status: 401 } },
    ],
    ["initial 403 without config", { statusCode: 403 }],
    [
      "initial permission_denied 403 without config",
      {
        status: false,
        type: "permission_error",
        code: "permission_denied",
        detail: "Forbidden",
        statusCode: 403,
        transportCode: "ERR_BAD_REQUEST",
      },
    ],
    ["initial user_not_found", { code: "user_not_found", statusCode: 404 }],
  ])(
    "clears the token and redirects to login immediately on %s without retry notice",
    async (_, error) => {
      sessionStorage.setItem(SS_KEY_USER_ID, "user-1");
      axios.get.mockRejectedValue(error);

      open();
      await pass(SECOND);

      expect(localStorage.getItem("accessToken")).toBeNull();
      expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
      expect(route()).toBe("/auth/jwt/login");
      expect(screen.queryByText(UNAVAILABLE_TITLE)).toBeNull();

      await pass(60 * SECOND);
      expect(asked()).toBe(1);
    },
  );

  it.each([
    ["waitlisted 403", { status: false, code: "waitlisted", statusCode: 403 }],
    [
      "no_workspace_access 403",
      { status: false, code: "no_workspace_access", statusCode: 403 },
    ],
    [
      "workspace_unavailable 403",
      { status: false, code: "workspace_unavailable", statusCode: 403 },
    ],
  ])("keeps the session and shows no retry notice on %s", async (_, error) => {
    axios.get.mockRejectedValue(error);

    open();
    await pass(SECOND);

    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
    expect(auth.loading).toBe(false);
    expect(screen.queryByText(UNAVAILABLE_TITLE)).toBeNull();

    await pass(60 * SECOND);
    expect(asked()).toBe(2);
  });
});
