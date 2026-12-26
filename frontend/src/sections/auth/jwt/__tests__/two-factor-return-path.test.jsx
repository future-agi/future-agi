import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { SS_KEY_TWO_FA_CHALLENGE } from "src/utils/sessionKeys";
import TwoFactorVerifyView from "../two-factor-verify-view";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  post: vi.fn(),
  login: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})), post: mocks.post },
  endpoints: {
    settings: { v2: { deploymentInfo: "/deployment-info/" } },
    twoFactor: {
      verify: {
        totp: "/2fa/verify/totp/",
        recovery: "/2fa/verify/recovery/",
        passkeyOptions: "/2fa/verify/passkey/options/",
        passkey: "/2fa/verify/passkey/",
      },
    },
  },
}));
vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: mocks.push, replace: vi.fn() }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: mocks.login }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  setRefreshToken: vi.fn(),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("@simplewebauthn/browser", () => ({
  startAuthentication: vi.fn(),
}));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));

// The real usePostLoginPath, fed a cached deployment-info response.
function renderVerify(mode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["deployment-info"], { data: { result: { mode } } });
  render(
    <QueryClientProvider client={client}>
      <TwoFactorVerifyView />
    </QueryClientProvider>,
  );
}

async function verifyWithCode() {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Authentication code"), "123456");
  await user.click(screen.getByRole("button", { name: "Verify" }));
}

describe("two-factor verification post-login path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState({}, "", paths.auth.jwt.twoFactor);
    // A challenge left by the login step (the page-refresh path).
    sessionStorage.setItem(
      SS_KEY_TWO_FA_CHALLENGE,
      JSON.stringify({
        challengeToken: "3fa85f64-5717-4562-b3fc-2c963f66afa6",
        methods: ["totp"],
      }),
    );
    mocks.post.mockResolvedValue({
      data: { access: "access-value", refresh: "refresh-value" },
    });
    mocks.login.mockResolvedValue(undefined);
  });

  it("lands on get-started for a stored Falcon AI page on self-hosted", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");
    renderVerify("oss");
    await verifyWithCode();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith(paths.dashboard.getstarted);
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("returns to a stored in-app page on self-hosted", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");
    renderVerify("oss");
    await verifyWithCode();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith("/dashboard/observe?tab=runs");
  });

  it("returns to a stored Falcon AI page on cloud", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");
    renderVerify("cloud");
    await verifyWithCode();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith("/dashboard/falcon-ai");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });
});
