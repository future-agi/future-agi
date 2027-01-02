/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { PRODUCT, writeLastProduct } from "src/sections/omega/shell/products";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import JwtLoginView from "../jwt-login-view";

const DEFAULT_PATH = "/dashboard/get-started";
const FALCON_PATH = "/dashboard/falcon-ai";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  login: vi.fn(),
  mode: { isOSS: false },
  enqueue: vi.fn(),
}));

vi.mock("src/routes/hooks", async () => ({
  useRouter: () => ({ push: mocks.push, replace: vi.fn() }),
  useParams: (await import("react-router-dom")).useParams,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: mocks.login }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  adoptRefreshCookie: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    auth: { login: "/login", service: () => "" },
    passkey: { authenticateOptions: "/options", authenticateVerify: "/verify" },
    invite: { accept_invitation: () => "/invite" },
  },
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn().mockResolvedValue("token"),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: mocks.mode.isOSS, isSuccess: true }),
  usePostLoginPath: () => DEFAULT_PATH,
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueue }),
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => true,
  startAuthentication: vi.fn().mockResolvedValue({ id: "example" }),
}));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/FormCheckboxField", () => ({
  FormCheckboxField: () => null,
}));
// Keep form validation and submit behavior real, without unrelated widgets.
vi.mock("src/components/hook-form", async () => {
  const { Controller, useFormContext } = await import("react-hook-form");
  const { default: FormProvider } = await import(
    "src/components/hook-form/form-provider"
  );
  return {
    default: FormProvider,
    RHFTextField: ({ name, label, type }) => {
      const { control } = useFormContext();
      return (
        <Controller
          control={control}
          name={name}
          render={({ field }) => (
            <label>
              {label}
              <input {...field} type={type} value={field.value ?? ""} />
            </label>
          )}
        />
      );
    },
  };
});

function renderLogin() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <Routes>
        <Route path="/auth/jwt/login" element={<JwtLoginView />} />
        <Route
          path="/auth/jwt/invitation/accept/:uuid/:token"
          element={<JwtLoginView />}
        />
      </Routes>
    </QueryClientProvider>,
  );
}

async function signIn(method = "password") {
  renderLogin();
  const user = userEvent.setup();
  if (method === "passkey") {
    await user.click(await screen.findByRole("button", { name: "Sign in with Passkey" }));
    return;
  }
  await user.type(await screen.findByLabelText("Email address"), "user@example.com");
  await user.type(screen.getByLabelText("Password"), "password");
  await user.click(screen.getByRole("button", { name: "Log in", exact: true }));
}

describe("login return path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    mocks.mode.isOSS = false;
    mocks.post.mockResolvedValue({ status: 200, data: {} });
    mocks.login.mockResolvedValue(undefined);
  });

  it.each([
    "/\\other.example",
    "//other.example",
    "https://other.example",
    "/\t/other.example",
  ])(
    "keeps post-login navigation inside the app (returnTo=%j)",
    async (returnTo) => {
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/login?returnTo=${encodeURIComponent(returnTo)}`,
      );
      await signIn();

      await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
      expect(mocks.push).toHaveBeenCalledWith(DEFAULT_PATH);
      expect(localStorage.getItem("redirectUrl")).toBeNull();
      expect(localStorage.getItem("initial-render")).toBeNull();
    },
  );

  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ["password", true],
    ["password", false],
    ["passkey", true],
    ["passkey", false],
  ])("returns after %s sign-in (invitation URL: %s)", async (method, invitation) => {
    const returnTo = "/mcp/authorize?request_id=x";
    const path = invitation ? "/auth/jwt/invitation/accept/id/example" : "/auth/jwt/login";
    if (invitation) mocks.get.mockRejectedValueOnce(new Error("Invitation unavailable"));
    window.history.replaceState({}, "", `${path}?returnTo=${encodeURIComponent(returnTo)}`);
    const replace = vi.fn(() => localStorage.getItem("redirectUrl"));
    vi.stubGlobal("location", { ...window.location, replace });
    await signIn(method);

    if (invitation) {
      await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith(returnTo));
      expect(replace).toHaveReturnedWith(null);
      expect(mocks.push).not.toHaveBeenCalled();
    } else {
      await waitFor(() => expect(mocks.push).toHaveBeenCalledExactlyOnceWith(returnTo));
      expect(replace).not.toHaveBeenCalled();
    }
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  describe("Falcon AI returnTo", () => {
    function openLoginReturningTo(returnTo) {
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/login?returnTo=${encodeURIComponent(returnTo)}`,
      );
    }

    it.each([FALCON_PATH, "/Dashboard/Falcon-AI/abc"])(
      "is not followed after sign-in on self-hosted (returnTo=%j)",
      async (returnTo) => {
        mocks.mode.isOSS = true;
        openLoginReturningTo(returnTo);
        await signIn();

        await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
        expect(mocks.push).toHaveBeenCalledWith(DEFAULT_PATH);
        expect(localStorage.getItem("initial-render")).toBeNull();
        expect(localStorage.getItem("redirectUrl")).toBeNull();
      },
    );

    it("is not stored when sign-in fails on self-hosted", async () => {
      mocks.mode.isOSS = true;
      mocks.post.mockRejectedValueOnce({ detail: "User not found" });
      openLoginReturningTo(FALCON_PATH);
      await signIn();

      await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
      expect(mocks.push).not.toHaveBeenCalled();
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    });

    it("is stored when sign-in fails on cloud", async () => {
      mocks.post.mockRejectedValueOnce({ detail: "User not found" });
      openLoginReturningTo(FALCON_PATH);
      await signIn();

      await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
      expect(mocks.push).not.toHaveBeenCalled();
      expect(localStorage.getItem("redirectUrl")).toBe(FALCON_PATH);
    });

    it("is followed after sign-in on cloud", async () => {
      openLoginReturningTo(FALCON_PATH);
      await signIn();

      await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
      expect(mocks.push).toHaveBeenCalledWith(FALCON_PATH);
      expect(localStorage.getItem("initial-render")).toBe("done");
    });

    it("opens the newly signed-in user's remembered AI Gateway section even when Omega Console is off", async () => {
      vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
      try {
        writeLastProduct("user-gw", PRODUCT.AI_GATEWAY);
        mocks.login.mockImplementationOnce(async () => {
          sessionStorage.setItem(SS_KEY_USER_ID, "user-gw");
        });
        window.history.replaceState({}, "", "/auth/jwt/login");
        await signIn();

        await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
        expect(mocks.push).toHaveBeenCalledWith(paths.dashboard.gateway.root);
      } finally {
        vi.unstubAllEnvs();
      }
    });
  });

  describe("existing-user invite accept returnTo", () => {
    const EXISTING_INVITE_PATH =
      "/auth/jwt/invitation/accept-existing/signed-token-example";

    it.each([false, true])(
      "returns to the accept-existing page after sign-in (isOSS=%s)",
      async (isOSS) => {
        mocks.mode.isOSS = isOSS;
        window.history.replaceState(
          {},
          "",
          `/auth/jwt/login?returnTo=${encodeURIComponent(EXISTING_INVITE_PATH)}`,
        );
        await signIn();

        await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
        expect(mocks.push).toHaveBeenCalledWith(EXISTING_INVITE_PATH);
        expect(localStorage.getItem("redirectUrl")).toBeNull();
      },
    );

    it("returns to the accept-existing page instead of org-removed when requires_org_setup is true", async () => {
      mocks.post.mockResolvedValueOnce({
        status: 200,
        data: { access: "access-token", requires_org_setup: true },
      });
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/login?returnTo=${encodeURIComponent(EXISTING_INVITE_PATH)}`,
      );
      await signIn();

      await waitFor(() => expect(mocks.login).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
      expect(mocks.push).toHaveBeenCalledWith(EXISTING_INVITE_PATH);
    });

    it("returns to the accept-existing page instead of setup-org when new_org is true", async () => {
      mocks.post.mockResolvedValueOnce({
        status: 200,
        data: { access: "access-token", new_org: true },
      });
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/login?returnTo=${encodeURIComponent(EXISTING_INVITE_PATH)}`,
      );
      await signIn();

      await waitFor(() => expect(mocks.login).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
      expect(mocks.push).toHaveBeenCalledWith(EXISTING_INVITE_PATH);
    });

    it("still redirects to org-removed when requires_org_setup is true without an invite returnTo", async () => {
      mocks.post.mockResolvedValueOnce({
        status: 200,
        data: { access: "access-token", requires_org_setup: true },
      });
      window.history.replaceState({}, "", "/auth/jwt/login");
      await signIn();

      await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
      expect(mocks.push).toHaveBeenCalledWith("/auth/jwt/org-removed");
      expect(mocks.login).not.toHaveBeenCalled();
    });

    it("returns to the accept-existing page after passkey sign-in when requires_org_setup is true", async () => {
      mocks.post
        .mockResolvedValueOnce({
          status: 200,
          data: { challenge: "challenge-value", session_id: "session-1" },
        })
        .mockResolvedValueOnce({
          status: 200,
          data: { access: "access-token", requires_org_setup: true },
        });
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/login?returnTo=${encodeURIComponent(EXISTING_INVITE_PATH)}`,
      );
      await signIn("passkey");

      await waitFor(() => expect(mocks.login).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
      expect(mocks.push).toHaveBeenCalledWith(EXISTING_INVITE_PATH);
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    });

    it("preserves the accept-existing return path when sign-in requires two-factor verification", async () => {
      mocks.post.mockResolvedValueOnce({
        status: 200,
        data: {
          requires_two_factor: true,
          challenge_token: "challenge-token-1",
          methods: ["totp", "passkey"],
        },
      });
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/login?returnTo=${encodeURIComponent(EXISTING_INVITE_PATH)}`,
      );
      await signIn();

      await waitFor(() =>
        expect(window.location.pathname).toBe("/auth/jwt/two-factor"),
      );
      expect(localStorage.getItem("redirectUrl")).toBe(EXISTING_INVITE_PATH);
      expect(mocks.login).not.toHaveBeenCalled();
    });
  });
});

describe("invitation accept step", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
  });

  it.each([
    ["an accepted link", () => mocks.get.mockResolvedValueOnce({ data: {} })],
    [
      "a link for another signed-in user",
      () =>
        mocks.get.mockRejectedValueOnce({ code: "authenticated_user_mismatch" }),
    ],
  ])("replaces the accept step in history for %s", async (_, respond) => {
    window.history.replaceState({}, "", "/auth/jwt/invitation/accept/id/example");
    const before = window.history.length;
    respond();
    renderLogin();
    await waitFor(() =>
      expect(window.location.pathname).toBe(
        "/auth/jwt/invitation/set-password/id/example",
      ),
    );
    // Back from the next page skips the used link.
    expect(window.history.length).toBe(before);
  });

  afterEach(() => vi.unstubAllGlobals());

  it.each(["/\\other.example", "//other.example", "https://other.example"])(
    "keeps the full-page exit inside the app (returnTo=%j)",
    async (returnTo) => {
      mocks.post.mockResolvedValue({ status: 200, data: {} });
      mocks.login.mockResolvedValue(undefined);
      mocks.get.mockRejectedValueOnce(new Error("Invitation unavailable"));
      window.history.replaceState(
        {},
        "",
        `/auth/jwt/invitation/accept/id/example?returnTo=${encodeURIComponent(returnTo)}`,
      );
      const replace = vi.fn();
      vi.stubGlobal("location", { ...window.location, replace });
      await signIn();
      await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith(DEFAULT_PATH));
    },
  );
});

describe("password success notice on the login page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  it.each([
    ["/auth/jwt/login", 1],
    ["/auth/jwt/invitation/accept/id/example", 0],
  ])("on %s shows a stored notice %i time(s)", async (path, times) => {
    if (path.includes("invitation")) {
      mocks.get.mockRejectedValueOnce(new Error("Invitation unavailable"));
    }
    sessionStorage.setItem(
      "passwordSuccessNotice",
      JSON.stringify({ id: "reset", at: Date.now() }),
    );
    window.history.replaceState({}, "", path);
    renderLogin();
    await screen.findByRole("button", { name: "Log in", exact: true });
    // The login card shows the notice inline.
    expect(
      screen.queryAllByText("New password set successfully"),
    ).toHaveLength(times);
  });
});

describe("login UTM params", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.mode.isOSS = false;
  });

  it("renders the sign-in form when returnTo is a lone percent sign", () => {
    window.history.replaceState(
      {},
      "",
      "/auth/jwt/login?returnTo=%25&utm_source=a",
    );
    renderLogin();

    expect(
      screen.getByRole("button", { name: "Log in", exact: true }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });

  it("keeps UTM keys from an in-app returnTo path", () => {
    window.history.replaceState(
      {},
      "",
      "/auth/jwt/login?returnTo=%2Fx%3Futm_source%3Da",
    );
    renderLogin();

    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });

  it("keeps UTM keys when returnTo has a literal percent sign", () => {
    const returnTo = encodeURIComponent("/x?utm_source=a&d=50%");
    window.history.replaceState({}, "", `/auth/jwt/login?returnTo=${returnTo}`);
    renderLogin();

    expect(
      screen.getByRole("button", { name: "Log in", exact: true }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });
});
