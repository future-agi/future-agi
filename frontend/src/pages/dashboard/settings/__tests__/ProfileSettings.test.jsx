import { describe, it, expect, vi, beforeEach } from "vitest";
import { enqueueSnackbar } from "notistack";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  updateUserData: vi.fn(),
  setSession: vi.fn(),
  adoptRefreshCookie: vi.fn(),
  refreshUser: vi.fn(),
  navigate: vi.fn(),
  // What GET /accounts/get-user-profile-details/ adds to name and email.
  passwordFacts: { has_password: true, signs_in_with_sso: false },
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mocks.get,
    post: mocks.post,
  },
  endpoints: {
    twoFactor: {
      status: "/accounts/2fa/status/",
    },
    stripe: {
      getUserProfileDetails: "/accounts/get-user-profile-details/",
      updateUserFullName: "/accounts/update-user-full-name/",
    },
    auth: {
      passwordResetInitiate: "/accounts/password-reset-initiate/",
      changePassword: "/accounts/change-password/",
    },
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    updateUserData: mocks.updateUserData,
    refreshUser: mocks.refreshUser,
  }),
}));

vi.mock("src/sections/settings/Security/TotpSection", () => ({
  default: ({ totp, onStatusChange }) => (
    <button data-testid="totp-section" onClick={onStatusChange}>
      totp:{String(totp?.enabled)}
    </button>
  ),
}));

vi.mock("src/sections/settings/Security/PasskeySection", () => ({
  default: ({ passkey }) => (
    <div data-testid="passkey-section">passkey:{String(passkey?.enabled)}</div>
  ),
}));

vi.mock("src/sections/settings/Security/RecoveryCodesSection", () => ({
  default: ({ remaining, hasTotp }) => (
    <div data-testid="recovery-codes-section">
      recovery:{remaining};hasTotp:{String(hasTotp)}
    </div>
  ),
}));

vi.mock("src/sections/settings/Account/CredentialsSinceInviteSection", () => ({
  default: () => null,
}));

vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {
    editNameClicked: "editNameClicked",
    restPassClicked: "restPassClicked",
    updateFullNameClicked: "updateFullNameClicked",
  },
  PropertyName: { formFields: "formFields" },
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});

vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: (...args) => mocks.setSession(...args),
  adoptRefreshCookie: (...args) => mocks.adoptRefreshCookie(...args),
}));

vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn() },
}));

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
    </HelmetProvider>,
  );
}

describe("ProfileSettings", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockImplementation((url) => {
      if (url === "/accounts/2fa/status/") {
        return Promise.resolve({
          data: {
            two_factor_enabled: true,
            methods: {
              totp: { enabled: true, confirmed_at: "2026-05-23T00:00:00Z" },
              passkey: { enabled: false, count: 0 },
            },
            recovery_codes_remaining: 4,
          },
        });
      }
      if (url === "/accounts/get-user-profile-details/") {
        return Promise.resolve({
          data: {
            name: "Kartik",
            email: "alex.tester@example.com",
            org_name: "Future AGI",
            ...mocks.passwordFacts,
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    mocks.passwordFacts = { has_password: true, signs_in_with_sso: false };
    mocks.refreshUser.mockResolvedValue({});
  });

  const openPage = async () => {
    const { default: ProfileSettings } = await import("../ProfileSettings");
    renderWithProviders(<ProfileSettings />);
    await screen.findByText("Kartik");
  };

  it("fits a phone: nothing is wider than the screen and the buttons wrap", async () => {
    await openPage();
    const card = screen.getByTestId("profile-details");
    expect(card).toHaveStyle({ width: "670px", maxWidth: "100%" });
    ["Full Name", "Email", "Password"].forEach((label) =>
      expect(within(card).getByText(label).parentElement).toHaveStyle({
        flexWrap: "wrap",
      }),
    );
    expect(
      screen.getByRole("button", { name: "Change Password" }).parentElement,
    ).toHaveStyle({ flexWrap: "wrap" });
  });

  it("mails a set-password link to an account that never had a password", async () => {
    mocks.passwordFacts = { has_password: false, signs_in_with_sso: false };
    const message =
      "If an account matches this address, you will receive an email with instructions on how to reset your password shortly.";
    mocks.post.mockResolvedValueOnce({
      status: 200,
      data: { status: true, result: { message } },
    });
    await openPage();

    expect(screen.getByText("Not set")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Set Password" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).queryByPlaceholderText("Enter current password"),
    ).not.toBeInTheDocument();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Email me a link" }),
    );

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/password-reset-initiate/",
        { email: "alex.tester@example.com" },
      ),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(message, {
        variant: "success",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("offers the link beside the form, for a password nobody kept", async () => {
    mocks.post.mockResolvedValueOnce({ data: { status: true, result: {} } });
    await openPage();
    fireEvent.click(screen.getByRole("button", { name: "Change Password" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByPlaceholderText("Enter current password"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Email me a link" }),
    );
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/password-reset-initiate/",
        { email: "alex.tester@example.com" },
      ),
    );
  });

  it("offers a single sign-on member neither, because the server does neither", async () => {
    mocks.passwordFacts = { has_password: true, signs_in_with_sso: true };
    await openPage();
    expect(
      await screen.findByText("Managed by your identity provider"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Change Password" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Reset Password" }),
    ).not.toBeInTheDocument();
  });

  it("does not call a reset sent when the server says it has no email", async () => {
    const message =
      "Email delivery is not configured on this deployment, so the reset link cannot be sent.";
    mocks.post.mockResolvedValueOnce({
      data: { status: true, result: { message } },
    });
    await openPage();
    fireEvent.click(screen.getByRole("button", { name: "Reset Password" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(message, {
        variant: "warning",
      }),
    );
  });

  it("opens a link the server hands back instead of saying it was mailed", async () => {
    mocks.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          message: "Use the link below to reset your password.",
          reset_link: "https://internal.example/auth/jwt/verify/uid1/token1",
        },
      },
    });
    await openPage();
    fireEvent.click(screen.getByRole("button", { name: "Reset Password" }));
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/auth/jwt/verify/uid1/token1",
        { state: { email: "alex.tester@example.com" } },
      ),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("names the hourly limit only for that answer, not for every 403", async () => {
    mocks.post.mockRejectedValueOnce({
      statusCode: 403,
      code: "2fa_required",
      message: "2FA required",
    });
    await openPage();
    const button = screen.getByRole("button", { name: "Reset Password" });
    fireEvent.click(button);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("2FA required", {
        variant: "error",
      }),
    );
    expect(button).toBeEnabled();

    mocks.post.mockRejectedValueOnce({
      statusCode: 403,
      result: {
        error: "Rate limit exceeded. Too many password reset requests.",
        error_code: "LOGIN_PASSWORD_RESET_RATE_LIMITED",
      },
    });
    fireEvent.click(button);
    expect(
      await screen.findByText(/reset request limit reached.*1 hour/i),
    ).toBeInTheDocument();
    expect(button).toBeDisabled();
  });

  it("says how long to wait when the hosted sign-in limit refuses a reset", async () => {
    // Status 429 with a Retry-After header, as the API client passes it on.
    mocks.post.mockRejectedValueOnce({
      statusCode: 429,
      retryAfterSeconds: 540,
      result: {
        error: "Too many authentication attempts.",
        error_code: "AUTH_RATE_LIMITED",
      },
    });
    await openPage();
    fireEvent.click(screen.getByRole("button", { name: "Reset Password" }));
    expect(
      await screen.findByText(/reset request limit reached.*9 minutes/i),
    ).toBeInTheDocument();
  });

  it("reads the signed-in user again after a second-factor change", async () => {
    await openPage();
    fireEvent.click(await screen.findByTestId("totp-section"));
    expect(mocks.refreshUser).toHaveBeenCalledTimes(1);
  });

  it("renders recovery codes from canonical snake_case 2FA status fields", async () => {
    const { default: ProfileSettings } = await import("../ProfileSettings");

    renderWithProviders(<ProfileSettings />);

    await waitFor(() => {
      expect(screen.getByText("Kartik")).toBeInTheDocument();
    });
    expect(await screen.findByTestId("totp-section")).toHaveTextContent(
      "totp:true",
    );
    expect(screen.getByTestId("passkey-section")).toHaveTextContent(
      "passkey:false",
    );
    expect(screen.getByTestId("recovery-codes-section")).toHaveTextContent(
      "recovery:4;hasTotp:true",
    );
  });

  it("opens Change Password dialog, calls POST /accounts/change-password/, and closes on success", async () => {
    mocks.post.mockResolvedValueOnce({
      status: 200,
      data: {
        status: true,
        result: {
          message: "Password changed successfully.",
          access: "fresh-access-token",
        },
      },
    });
    const { default: ProfileSettings } = await import("../ProfileSettings");

    renderWithProviders(<ProfileSettings />);

    fireEvent.click(
      await screen.findByRole("button", { name: "Change Password" }),
    );

    const dialog = await screen.findByRole("dialog");
    fireEvent.change(
      within(dialog).getByPlaceholderText("Enter current password"),
      { target: { value: "CurrentPass1!" } },
    );
    fireEvent.change(within(dialog).getByPlaceholderText("New password"), {
      target: { value: "UpdatedPass9!" },
    });
    fireEvent.change(
      within(dialog).getByPlaceholderText("Confirm new password"),
      { target: { value: "UpdatedPass9!" } },
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: /^Change Password$/ }),
    );

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith("/accounts/change-password/", {
        current_password: "CurrentPass1!",
        new_password: "UpdatedPass9!",
        repeat_password: "UpdatedPass9!",
      });
    });

    expect(mocks.setSession).toHaveBeenCalledWith("fresh-access-token");
    expect(mocks.adoptRefreshCookie).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    // One more answer from the API hands the new token to open sockets.
    const profileReads = mocks.get.mock.calls.filter(
      ([url]) => url === "/accounts/get-user-profile-details/",
    );
    expect(profileReads).toHaveLength(2);
  });
});
