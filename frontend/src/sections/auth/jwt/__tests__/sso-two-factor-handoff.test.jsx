import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { bootstrapSamlSession } from "src/auth/saml-bootstrap";
import { SS_KEY_TWO_FA_CHALLENGE } from "src/utils/sessionKeys";
import {
  clearTwoFactorChallenge,
  isValidChallengeToken,
  readTwoFactorChallenge,
  storeTwoFactorChallenge,
} from "src/utils/twoFactorChallenge";
import TwoFactorVerifyView from "../two-factor-verify-view";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  post: vi.fn(),
  login: vi.fn(),
  startAuthentication: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() => new Promise(() => {})),
    post: mocks.post,
    defaults: { headers: { common: {} } },
  },
  endpoints: {
    settings: { v2: { deploymentInfo: "/deployment-info/" } },
    auth: { handoffRedeem: "/accounts/handoff/redeem/" },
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
  startAuthentication: mocks.startAuthentication,
}));

const TOKEN = "3fa85f64-5717-4562-b3fc-2c963f66afa6";

function renderVerify() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["deployment-info"], {
    data: { result: { mode: "cloud" } },
  });
  render(
    <QueryClientProvider client={client}>
      <TwoFactorVerifyView />
    </QueryClientProvider>,
  );
}

describe("SSO sign-in with a second factor", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    mocks.login.mockResolvedValue(undefined);
  });

  it("verifies the challenge the SSO arrival carried and goes to next", async () => {
    window.history.replaceState(
      null,
      "",
      `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=passkey%2Crecovery&next=%2Fdashboard%2Fobserve&auth=google`,
    );
    expect(bootstrapSamlSession()).toBe(false);
    expect(window.location.pathname).toBe(paths.auth.jwt.twoFactor);

    mocks.post.mockImplementation(async (url) =>
      url === "/2fa/verify/passkey/options/"
        ? { data: { session_id: "session-1", challenge: "c" } }
        : { data: { access: "access-value" } },
    );
    mocks.startAuthentication.mockResolvedValue({ id: "credential-1" });

    renderVerify();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: "Verify with passkey" }),
    );

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith("/2fa/verify/passkey/options/", {
      challenge_token: TOKEN,
    });
    expect(mocks.post).toHaveBeenCalledWith("/2fa/verify/passkey/", {
      challenge_token: TOKEN,
      session_id: "session-1",
      credential: { id: "credential-1" },
    });
    expect(mocks.push).toHaveBeenCalledWith("/dashboard/observe");
    expect(sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE)).toBeNull();
  });
});

describe("twoFactorChallenge storage", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it("reads back what was stored", () => {
    storeTwoFactorChallenge({
      challengeToken: TOKEN,
      methods: ["totp"],
    });
    expect(readTwoFactorChallenge()).toEqual({
      challengeToken: TOKEN,
      methods: ["totp"],
    });
  });

  it.each([
    ["a short token", JSON.stringify({ challengeToken: "short" })],
    [
      "a token that is not a UUID",
      JSON.stringify({ challengeToken: "sso-challenge-token-value" }),
    ],
    ["a token that is not a string", JSON.stringify({ challengeToken: 12 })],
    ["malformed JSON", "{not json"],
    ["null", "null"],
  ])("rejects and removes %s", (_label, raw) => {
    sessionStorage.setItem(SS_KEY_TWO_FA_CHALLENGE, raw);
    expect(readTwoFactorChallenge()).toEqual({});
    expect(sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE)).toBeNull();
  });

  it("returns nothing when no challenge is stored", () => {
    expect(readTwoFactorChallenge()).toEqual({});
  });

  it("clears the stored challenge", () => {
    storeTwoFactorChallenge({ challengeToken: TOKEN, methods: [] });
    clearTwoFactorChallenge();
    expect(sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE)).toBeNull();
  });
});

describe("isValidChallengeToken", () => {
  it("accepts a UUID", () => {
    expect(isValidChallengeToken(TOKEN)).toBe(true);
  });

  it.each([
    ["a non-UUID string", "sso-challenge-token-value"],
    ["a short string", "short"],
    ["an empty string", ""],
    ["a number", 12],
    ["null", null],
    ["undefined", undefined],
  ])("rejects %s", (_label, token) => {
    expect(isValidChallengeToken(token)).toBe(false);
  });
});
