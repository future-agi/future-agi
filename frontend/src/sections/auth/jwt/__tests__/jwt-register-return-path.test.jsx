/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { enqueueSnackbar } from "src/components/snackbar";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import JwtRegisterView from "../jwt-register-view";

const DEFAULT_PATH = "/dashboard/falcon-ai";
const OUTSIDE_APP_VALUES = ["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"];

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  register: vi.fn(),
  login: vi.fn(),
  mode: { isOSS: false },
}));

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
    isSuccess: true,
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
  await user.type(screen.getByLabelText("Full Name"), "Test User");
  await user.type(screen.getByLabelText("Email ID"), "user@example.com");
  await user.type(screen.getByLabelText("Set Password"), "password-1");
  await user.type(screen.getByLabelText("Confirm Password"), "password-1");
  await user.click(
    screen.getByRole("button", { name: "Continue", exact: true }),
  );
}

// Cloud asks for a work email and sets the password from an emailed link.
async function signUpCloud() {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Full Name"), "Test User");
  await user.type(
    screen.getByLabelText("Business Email ID"),
    "user@company.test",
  );
  await user.click(
    screen.getByRole("button", { name: "Continue", exact: true }),
  );
}

describe("register return path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    getRecaptchaToken.mockResolvedValue("token");
    mocks.mode.isOSS = false;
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

        await userEvent.setup().click(
          screen.getByRole("button", { name: "Continue with SSO/SAML" }),
        );

        expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
        expect(localStorage.getItem("redirectUrl")).toBeNull();
      },
    );

    it("stores an in-app path", async () => {
      openRegisterAt("/mcp/authorize?request_id=x");

      await userEvent.setup().click(
        screen.getByRole("button", { name: "Continue with SSO/SAML" }),
      );

      expect(mocks.navigate).toHaveBeenCalledWith(paths.auth.jwt.sso);
      expect(localStorage.getItem("redirectUrl")).toBe(
        "/mcp/authorize?request_id=x",
      );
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
  });
});

// Every edition asks the site helper for a proof; the build's site key, not
// the edition, decides what it returns ("" when no key is set).
describe("sign-up verification proof", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    getRecaptchaToken.mockResolvedValue("token");
    mocks.register.mockResolvedValue({
      result: { access: "access-value", new_org: false },
    });
    mocks.login.mockResolvedValue(undefined);
  });

  describe.each([
    ["self-hosted", true, signUpSelfHosted],
    ["cloud", false, signUpCloud],
  ])("%s", (_edition, isOSS, signUp) => {
    beforeEach(() => {
      mocks.mode.isOSS = isOSS;
    });

    it.each(["signup-proof", ""])(
      "sends the site helper's proof (%j)",
      async (proof) => {
        getRecaptchaToken.mockResolvedValue(proof);
        openRegisterAtSearch("");
        await signUp();

        await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
        expect(mocks.register).toHaveBeenCalledWith(
          expect.objectContaining({ recaptcha_response: proof }),
        );
        expect(getRecaptchaToken).toHaveBeenCalledTimes(1);
        expect(getRecaptchaToken).toHaveBeenCalledWith("signup");
      },
    );

    it("does not sign up when the helper is not ready", async () => {
      getRecaptchaToken.mockRejectedValue(new Error("recaptcha-not-ready"));
      openRegisterAtSearch("");
      await signUp();

      expect(
        await screen.findByText(/Verification could not load/),
      ).toBeInTheDocument();
      expect(getRecaptchaToken).toHaveBeenCalledWith("signup");
      expect(mocks.register).not.toHaveBeenCalled();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });
  });
});

describe("register UTM params", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mocks.mode.isOSS = false;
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
      screen.getByLabelText("Email ID").closest(`.${AUTH_REPLAY_MASK_CLASS}`),
    ).not.toBeNull();
  });
});
