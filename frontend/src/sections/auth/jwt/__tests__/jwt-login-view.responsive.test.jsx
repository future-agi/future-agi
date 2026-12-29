/* eslint-disable react/prop-types */
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render as rtlRender, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import JwtLoginView from "../jwt-login-view";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  login: vi.fn(),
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
  setRefreshToken: vi.fn(),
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
  Events: { forgotPasswordClicked: "forgotPasswordClicked" },
  PropertyName: { click: "click" },
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
  usePostLoginPath: () => "/dashboard/falcon-ai",
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueue }),
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => false,
  startAuthentication: vi.fn(),
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/sections/auth/signal/use-signal-canvas", () => ({
  default: () => ({ current: null }),
}));

afterEach(() => {
  cleanup();
});

function renderLogin() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return rtlRender(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/auth/jwt/login"]}>
        <Routes>
          <Route path="/auth/jwt/login" element={<JwtLoginView />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("JwtLoginView responsive layout and control isolation", () => {
  it("keeps Forgot password separate from Remember me so clicking Forgot password never toggles the checkbox", async () => {
    const user = userEvent.setup();
    renderLogin();

    const emailInput = screen.getByLabelText(/email/i);
    const passwordInput = screen.getByLabelText("Password");
    const rememberCheckbox = screen.getByRole("checkbox", {
      name: /remember me/i,
    });
    const forgotLink = screen.getByRole("link", {
      name: /forgot password/i,
    });

    expect(emailInput).toBeInTheDocument();
    expect(passwordInput).toBeInTheDocument();
    expect(forgotLink).toHaveAttribute("href", "/auth/jwt/forget-password");

    const rememberLabel = rememberCheckbox.closest("label");
    expect(rememberLabel).not.toBeNull();
    expect(rememberLabel.contains(forgotLink)).toBe(false);
    expect(forgotLink.closest(".sg-label")).not.toBeNull();
    expect(rememberCheckbox).toBeChecked();

    // Prevent jsdom navigation warning while exercising real click event dispatch.
    forgotLink.addEventListener("click", (event) => event.preventDefault());
    await user.click(forgotLink);
    expect(rememberCheckbox).toBeChecked();

    await user.click(rememberLabel);
    expect(rememberCheckbox).not.toBeChecked();
  });

  it("enforces full-width phone layout and anchored checkbox styles in signal.css", () => {
    const currentDir = dirname(fileURLToPath(import.meta.url));
    const css = readFileSync(
      resolve(currentDir, "../../signal/signal.css"),
      "utf8",
    );

    const mobileBlockMatch = css.match(
      /@media\s*\(max-width:\s*760px\)\s*\{([\s\S]*?)\n\}/,
    );
    expect(mobileBlockMatch).not.toBeNull();
    expect(mobileBlockMatch[1]).toMatch(/\.sg-card[\s\S]*?width:\s*100%/);
    expect(mobileBlockMatch[1]).toMatch(/\.sg-card[\s\S]*?padding:\s*20px/);

    const labelBlockMatch = css.match(/\.sg-label\s*\{([^}]*)\}/);
    expect(labelBlockMatch).not.toBeNull();
    expect(labelBlockMatch[1]).toMatch(/flex-wrap:\s*wrap/);

    const checkBlockMatch = css.match(/\.sg-check\s*\{([^}]*)\}/);
    expect(checkBlockMatch).not.toBeNull();
    expect(checkBlockMatch[1]).toMatch(/position:\s*relative/);
  });
});
