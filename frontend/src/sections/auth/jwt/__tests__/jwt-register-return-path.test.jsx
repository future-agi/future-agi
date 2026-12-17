/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import JwtRegisterView from "../jwt-register-view";
import { RECAPTCHA_UNAVAILABLE_MESSAGE } from "../recaptcha-alert";

const DEFAULT_PATH = "/dashboard/get-started";
const FALCON_PATH = "/dashboard/falcon-ai";
const OUTSIDE_APP_VALUES = ["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"];

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  register: vi.fn(),
  login: vi.fn(),
  mode: { isOSS: false, isSuccess: true, confirmed: true },
  siteKey: "",
}));

// The site key a deployment is built or started with; each test sets it.
vi.mock("src/config-global", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get GOOGLE_SITE_KEY() {
      return mocks.siteKey;
    },
  };
});

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    register: mocks.register,
    login: mocks.login,
    marketplaceRegister: vi.fn(),
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    auth: { login: "/login", service: () => "", gcpSignUp: "", awsSignUp: "" },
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
  useDeploymentMode: () => ({
    isOSS: mocks.mode.isOSS,
    isCloud: !mocks.mode.isOSS,
    isSuccess: mocks.mode.isSuccess && mocks.mode.confirmed,
  }),
  usePostLoginPath: () => DEFAULT_PATH,
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));
vi.mock("../password-sent-view", () => ({ default: () => null }));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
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

function openRegisterAtSearch(search) {
  window.history.replaceState({}, "", `/auth/jwt/register${search}`);
  render(<JwtRegisterView />);
}

function openRegisterAt(returnTo) {
  openRegisterAtSearch(`?returnTo=${encodeURIComponent(returnTo)}`);
}

async function signUpSelfHosted() {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Full name"), "Test User");
  await user.type(screen.getByLabelText("Email address"), "user@example.com");
  await user.type(screen.getByLabelText("Set password"), "password-1");
  await user.type(screen.getByLabelText("Confirm password"), "password-1");
  await user.click(
    screen.getByRole("button", { name: "Create account", exact: true }),
  );
}

async function signUpCloud() {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Full name"), "Test User");
  // Cloud asks for a work address, so the domain is not a public mail one.
  // The field reads "Work email" once cloud mode is confirmed, and "Email
  // address" before that.
  await user.type(
    screen.getByLabelText(/^(Work email|Email address)$/),
    "person@northwind-labs.dev",
  );
  await user.click(
    screen.getByRole("button", { name: "Create account", exact: true }),
  );
}

describe("register return path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.mode.isOSS = false;
    mocks.mode.isSuccess = true;
    mocks.mode.confirmed = true;
    mocks.register.mockResolvedValue({
      result: { access: "access-value", new_org: false },
    });
    mocks.login.mockResolvedValue(undefined);
  });

  describe("stored value before single sign-on", () => {
    it.each(OUTSIDE_APP_VALUES)(
      "does not store a value outside the app (returnTo=%j)",
      async (returnTo) => {
        openRegisterAt(returnTo);

        await userEvent
          .setup()
          .click(
            screen.getByRole("button", { name: "Continue with SSO/SAML" }),
          );

        expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
        expect(localStorage.getItem("redirectUrl")).toBeNull();
      },
    );

    it("stores an in-app path", async () => {
      openRegisterAt("/mcp/authorize?request_id=x");

      await userEvent
        .setup()
        .click(screen.getByRole("button", { name: "Continue with SSO/SAML" }));

      expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
      expect(localStorage.getItem("redirectUrl")).toBe(
        "/mcp/authorize?request_id=x",
      );
    });

    it("does not store a Falcon AI page while the mode reads as self-hosted", async () => {
      // A failed deployment probe reads as self-hosted but keeps SSO visible.
      mocks.mode.isOSS = true;
      mocks.mode.isSuccess = false;
      openRegisterAt(FALCON_PATH);

      await userEvent.setup().click(
        screen.getByRole("button", { name: "Continue with SSO/SAML" }),
      );

      expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    });

    it("stores a Falcon AI page on cloud", async () => {
      openRegisterAt(FALCON_PATH);

      await userEvent.setup().click(
        screen.getByRole("button", { name: "Continue with SSO/SAML" }),
      );

      expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
      expect(localStorage.getItem("redirectUrl")).toBe(FALCON_PATH);
    });
  });

  describe("navigation after self-hosted sign-up", () => {
    beforeEach(() => {
      mocks.mode.isOSS = true;
    });

    it.each(OUTSIDE_APP_VALUES)(
      "keeps navigation inside the app (returnTo=%j)",
      async (returnTo) => {
        openRegisterAt(returnTo);
        await signUpSelfHosted();

        await waitFor(() => expect(mocks.navigate).toHaveBeenCalledTimes(1));
        expect(mocks.navigate).toHaveBeenCalledWith(DEFAULT_PATH);
        expect(localStorage.getItem("initial-render")).toBeNull();
        expect(localStorage.getItem("redirectUrl")).toBeNull();
      },
    );

    it("returns to an in-app path", async () => {
      openRegisterAt("/mcp/authorize?request_id=x");
      await signUpSelfHosted();

      await waitFor(() => expect(mocks.navigate).toHaveBeenCalledTimes(1));
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/mcp/authorize?request_id=x",
      );
      expect(localStorage.getItem("initial-render")).toBe("done");
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    });

    it.each([FALCON_PATH, "/dashboard%2Ffalcon-ai"])(
      "does not return to a Falcon AI page (returnTo=%j)",
      async (returnTo) => {
        openRegisterAt(returnTo);
        await signUpSelfHosted();

        await waitFor(() => expect(mocks.navigate).toHaveBeenCalledTimes(1));
        expect(mocks.navigate).toHaveBeenCalledWith(DEFAULT_PATH);
        expect(localStorage.getItem("initial-render")).toBeNull();
        expect(localStorage.getItem("redirectUrl")).toBeNull();
      },
    );
  });
});

describe("sign-up proof", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.mode.isOSS = true;
    mocks.mode.confirmed = true;
    mocks.siteKey = "";
    mocks.register.mockResolvedValue({
      result: { access: "access-value", new_org: false },
    });
    mocks.login.mockResolvedValue(undefined);
  });

  it("asks for a proof on a self-hosted install with a site key", async () => {
    mocks.siteKey = "configured-site-key";
    openRegisterAtSearch("");
    await signUpSelfHosted();

    await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
    expect(getRecaptchaToken).toHaveBeenCalledTimes(1);
    expect(getRecaptchaToken).toHaveBeenCalledWith("signup");
    expect(mocks.register.mock.calls[0][0]).toMatchObject({
      recaptcha_response: "token",
    });
  });

  it("signs up without a proof on a self-hosted install with no site key", async () => {
    openRegisterAtSearch("");
    await signUpSelfHosted();

    await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
    expect(getRecaptchaToken).not.toHaveBeenCalled();
    expect(mocks.register.mock.calls[0][0]).toMatchObject({
      recaptcha_response: "",
    });
  });

  it("does not sign up when the proof cannot be had", async () => {
    mocks.siteKey = "configured-site-key";
    getRecaptchaToken.mockRejectedValueOnce(new Error("not ready"));
    openRegisterAtSearch("");
    await signUpSelfHosted();

    await waitFor(() => expect(getRecaptchaToken).toHaveBeenCalledTimes(1));
    expect(mocks.register).not.toHaveBeenCalled();
  });

  it("asks for a proof on cloud, with no site key in the build", async () => {
    mocks.mode.isOSS = false;
    openRegisterAtSearch("");
    await signUpCloud();

    await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
    expect(getRecaptchaToken).toHaveBeenCalledTimes(1);
    expect(getRecaptchaToken).toHaveBeenCalledWith("signup");
    expect(mocks.register.mock.calls[0][0]).toMatchObject({
      recaptcha_response: "token",
    });
  });

  it("does not sign up on cloud when the proof cannot load", async () => {
    mocks.mode.isOSS = false;
    getRecaptchaToken.mockRejectedValueOnce(new Error("not ready"));
    openRegisterAtSearch("");
    await signUpCloud();

    expect(
      await screen.findByText(RECAPTCHA_UNAVAILABLE_MESSAGE),
    ).toBeInTheDocument();
    expect(getRecaptchaToken).toHaveBeenCalledTimes(1);
    expect(mocks.register).not.toHaveBeenCalled();
  });

  it("asks for a proof while the deployment mode is not confirmed", async () => {
    mocks.mode.confirmed = false;
    openRegisterAtSearch("");
    await signUpCloud();

    await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
    expect(getRecaptchaToken).toHaveBeenCalledWith("signup");
    expect(mocks.register.mock.calls[0][0]).toMatchObject({
      recaptcha_response: "token",
    });
  });
});

describe("register UTM params", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.mode.isOSS = false;
    mocks.mode.isSuccess = true;
  });

  it("renders the sign-up form when returnTo is a lone percent sign", () => {
    openRegisterAtSearch("?returnTo=%25&utm_source=a");

    expect(
      screen.getByRole("button", { name: "Continue with SSO/SAML" }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });

  it("keeps UTM keys from an in-app returnTo path", () => {
    openRegisterAtSearch("?returnTo=%2Fx%3Futm_source%3Da");

    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });

  it("keeps UTM keys when returnTo has a literal percent sign", () => {
    openRegisterAt("/x?utm_source=a&d=50%");

    expect(
      screen.getByRole("button", { name: "Continue with SSO/SAML" }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("utm_params")).toBe("utm_source=a");
  });
});

describe("register replay masking", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.mode.isOSS = true;
  });

  it("renders the sign-up form under the replay text-mask class", () => {
    openRegisterAtSearch("");

    expect(
      screen.getByLabelText("Email address").closest(`.${AUTH_REPLAY_MASK_CLASS}`),
    ).not.toBeNull();
  });
});
