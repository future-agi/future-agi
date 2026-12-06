/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import JwtLoginView from "../jwt-login-view";

const DEFAULT_PATH = "/dashboard/get-started";
const FALCON_PATH = "/dashboard/falcon-ai";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  post: vi.fn(),
  login: vi.fn(),
  mode: { isOSS: false },
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: mocks.push, replace: vi.fn() }),
  useParams: () => ({}),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: mocks.login }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  setRefreshToken: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: mocks.post },
  endpoints: {
    auth: { login: "/login", service: () => "" },
    passkey: {},
    invite: { accept_invitation: () => "" },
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
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => false,
  startAuthentication: vi.fn(),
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
      <JwtLoginView />
    </QueryClientProvider>,
  );
}

async function signIn() {
  renderLogin();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Email address"), "user@example.com");
  await user.type(screen.getByLabelText("Password"), "password");
  await user.click(
    screen.getByRole("button", { name: "Continue", exact: true }),
  );
}

describe("login return path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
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

  it("returns to an in-app path after sign-in", async () => {
    const returnTo = "/mcp/authorize?request_id=x";
    window.history.replaceState(
      {},
      "",
      `/auth/jwt/login?returnTo=${encodeURIComponent(returnTo)}`,
    );
    await signIn();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith(returnTo);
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
      screen.getByRole("button", { name: "Continue", exact: true }),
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
      screen.getByRole("button", { name: "Continue", exact: true }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });
});
