import React, { useContext } from "react";
import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthGuard, GuestGuard } from "src/auth/guard";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";

// The start-up read is refused with 429: the person is still signed in, so
// the page says why it waits and opens by itself. The real provider and the
// real guards; only the HTTP client and the pages around them are stand-ins.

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
const NOTICE = "Too many requests";
const SECOND = 1000;

// The shared client rejects with the body, the status as `statusCode` and,
// for a 429, the readable Retry-After as `retryAfterSeconds`.
const tooMany = (retryAfterSeconds) => ({
  status: false,
  detail: "Rate limit exceeded",
  statusCode: 429,
  retryAfterSeconds,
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

describe("a start-up read answered with 429", () => {
  it("says so, keeps the session, and opens the page when the wait is over", async () => {
    sessionStorage.setItem("organizationId", "org-1");
    sessionStorage.setItem("workspaceId", "ws-1");
    axios.get
      .mockRejectedValueOnce(tooMany(20))
      .mockResolvedValue({ data: USER });
    open();
    await pass(SECOND);

    expect(screen.getByRole("heading", { name: NOTICE })).toBeInTheDocument();
    expect(screen.queryByText("The page")).toBeNull();
    expect(route()).toBe("/dashboard/develop");
    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
    expect(sessionStorage.getItem("organizationId")).toBe("org-1");
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-1");
    // Not signed out for the providers around the page: they would drop the
    // tab's workspace.
    expect(auth.unauthenticated).toBe(false);

    await pass(18 * SECOND);
    expect(asked()).toBe(1);
    await pass(6 * SECOND);
    expect(asked()).toBe(2);
    expect(screen.getByText("The page")).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();

    await pass(600 * SECOND);
    expect(asked()).toBe(2);
  });

  it("takes the page's first splash away, so the words can be read", async () => {
    const splash = document.createElement("div");
    splash.id = "boot-splash";
    document.body.append(splash);
    axios.get.mockRejectedValue(tooMany(60));
    open();
    await pass(SECOND);
    await pass(SECOND);
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(document.getElementById("boot-splash")).toBeNull();
  });

  it("waits a minute when the time to wait is missing or can't be read", async () => {
    axios.get
      .mockRejectedValueOnce(tooMany(undefined))
      .mockResolvedValue({ data: USER });
    open();
    await pass(59 * SECOND);
    expect(asked()).toBe(1);
    expect(screen.getByText(/in about a minute/)).toBeInTheDocument();
    await pass(14 * SECOND);
    expect(asked()).toBe(2);
    expect(screen.getByText("The page")).toBeInTheDocument();
  });

  it("neither asks at once for a wait of 0 nor sits out an hour", async () => {
    axios.get
      .mockRejectedValueOnce(tooMany(0))
      .mockRejectedValueOnce(tooMany(3600))
      .mockResolvedValue({ data: USER });
    open();
    await pass(4 * SECOND);
    expect(asked()).toBe(1);
    await pass(3 * SECOND);
    expect(asked()).toBe(2);
    expect(screen.getByText(/in a few minutes/)).toBeInTheDocument();
    await pass(290 * SECOND);
    expect(asked()).toBe(2);
    await pass(75 * SECOND);
    expect(asked()).toBe(3);
    expect(screen.getByText("The page")).toBeInTheDocument();
  });

  it("waits anew after every 429, with the words still there, one question at a time", async () => {
    axios.get.mockRejectedValue(tooMany(10));
    open();
    await pass(SECOND);
    for (let turn = 1; turn <= 5; turn += 1) {
      expect(asked()).toBe(turn);
      expect(screen.getByText(NOTICE)).toBeInTheDocument();
      await pass(12 * SECOND);
    }
    expect(asked()).toBe(6);
    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
  });

  it("spreads the questions of many tabs", async () => {
    const at = async (random) => {
      vi.spyOn(Math, "random").mockReturnValue(random);
      axios.get.mockReset();
      axios.get.mockRejectedValue(tooMany(60));
      const view = open();
      await pass(0);
      let waited = 0;
      while (asked() < 2 && waited < 100) {
        await pass(SECOND);
        waited += 1;
      }
      view.unmount();
      return waited;
    };
    const first = await at(0);
    const last = await at(0.99);
    expect(first).toBe(60);
    expect(last).toBeGreaterThanOrEqual(first + 8);
  });

  it("asks from a tab nobody looks at only once somebody does", async () => {
    const visibility = vi
      .spyOn(document, "visibilityState", "get")
      .mockReturnValue("hidden");
    axios.get
      .mockRejectedValueOnce(tooMany(10))
      .mockResolvedValue({ data: USER });
    open();
    await pass(300 * SECOND);
    expect(asked()).toBe(1);
    visibility.mockReturnValue("visible");
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await pass(0);
    expect(asked()).toBe(2);
    expect(screen.getByText("The page")).toBeInTheDocument();
  });

  it("leaves no timer behind when the page goes away or the person signs out", async () => {
    axios.get.mockRejectedValue(tooMany(10));
    axios.post.mockResolvedValue({});
    const view = open();
    await pass(SECOND);
    view.unmount();
    await pass(300 * SECOND);
    expect(asked()).toBe(1);

    open();
    await pass(SECOND);
    expect(asked()).toBe(2);
    await act(() => auth.logout());
    await pass(300 * SECOND);
    expect(asked()).toBe(2);
    expect(auth.unauthenticated).toBe(true);
    expect(route()).toBe("/auth/jwt/login");
  });

  it("a sign-out during the read ends the loading, whatever the read answers", async () => {
    let refuse;
    axios.get.mockReturnValue(
      new Promise((_, reject) => {
        refuse = reject;
      }),
    );
    axios.post.mockResolvedValue({});
    open();
    await pass(0);
    expect(auth.loading).toBe(true);
    await act(() => auth.logout());
    refuse(tooMany(10));
    await pass(300 * SECOND);
    expect(asked()).toBe(1);
    expect(auth.unauthenticated).toBe(true);
    expect(route()).toBe("/auth/jwt/login");
  });

  it("keeps a sign-in page usable meanwhile, and goes on by itself", async () => {
    axios.get
      .mockRejectedValueOnce(tooMany(20))
      .mockResolvedValue({ data: USER });
    window.history.replaceState(null, "", "/auth/jwt/login");
    open({ Guard: GuestGuard });
    await pass(SECOND);
    expect(screen.getByText("The page")).toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).toBeNull();
    await pass(25 * SECOND);
    expect(auth.authenticated).toBe(true);
  });
});

describe("every other refusal of the start-up read, as before", () => {
  it.each([
    ["a 401", { statusCode: 401 }],
    ["a 403 of the read itself", { statusCode: 403 }],
    [
      "a permission_denied 403 of the read itself",
      {
        status: false,
        code: "permission_denied",
        statusCode: 403,
        transportCode: "ERR_BAD_REQUEST",
      },
    ],
  ])("%s ends the session at once and opens sign-in", async (_, error) => {
    sessionStorage.setItem(SS_KEY_USER_ID, "user-1");
    axios.get.mockRejectedValue(error);
    open();
    await pass(SECOND);
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    expect(route()).toBe("/auth/jwt/login");
    expect(screen.queryByText(NOTICE)).toBeNull();
    await pass(600 * SECOND);
    expect(asked()).toBe(1);
  });

  it.each([
    [
      "a waitlisted 403",
      { status: false, code: "waitlisted", statusCode: 403 },
    ],
    [
      "a no_workspace_access 403",
      { status: false, code: "no_workspace_access", statusCode: 403 },
    ],
    [
      "a workspace_unavailable 403",
      { status: false, code: "workspace_unavailable", statusCode: 403 },
    ],
  ])("%s keeps the session and starts no waiting", async (_, error) => {
    axios.get.mockRejectedValue(error);
    open();
    await pass(SECOND);
    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
    expect(auth.loading).toBe(false);
    expect(screen.queryByText(NOTICE)).toBeNull();
    await pass(600 * SECOND);
    expect(asked()).toBe(2);
  });
});
