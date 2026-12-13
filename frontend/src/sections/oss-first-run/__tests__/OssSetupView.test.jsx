import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import OssSetupView from "../OssSetupView";

const h = vi.hoisted(() => ({
  navigate: vi.fn(),
  authenticated: false,
  accountExists: false,
  lastRedirect: null,
}));

vi.mock("react-router-dom", () => ({
  Navigate: ({ to }) => {
    h.lastRedirect = to;
    return null;
  },
  useNavigate: () => h.navigate,
}));
vi.mock("src/routes/paths", () => ({
  paths: {
    auth: { jwt: { login: "/auth/jwt/login", register: "/auth/jwt/register" } },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: h.authenticated }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: true,
    accountExists: h.accountExists,
    isLoading: false,
    isSuccess: true,
  }),
  usePostLoginPath: () => "/dashboard",
}));
vi.mock("src/components/loading-screen", () => ({ SplashScreen: () => null }));
vi.mock("../OssSetupShell", () => ({ default: ({ children }) => children }));
vi.mock("../HorizontalSpaceship", () => ({ default: () => null }));
vi.mock("../LaunchModeStep", () => ({
  default: ({ onContinue }) => (
    <button type="button" onClick={onContinue}>
      Pick mode
    </button>
  ),
}));
// Continue as the validation step sends it, with what the server said.
vi.mock("../ValidationStep", () => ({
  default: ({ onContinue }) => (
    <>
      <button type="button" onClick={() => onContinue({ accountExists: true })}>
        Continue with an account
      </button>
      <button
        type="button"
        onClick={() => onContinue({ accountExists: false })}
      >
        Continue without one
      </button>
    </>
  ),
}));
vi.mock("../ossFlowState", () => ({ markValidationDone: vi.fn() }));

const continueWith = (label) => {
  render(<OssSetupView />);
  fireEvent.click(screen.getByRole("button", { name: "Pick mode" }));
  fireEvent.click(screen.getByRole("button", { name: label }));
};

beforeEach(() => {
  vi.clearAllMocks();
  h.authenticated = false;
  h.accountExists = false;
  h.lastRedirect = null;
});

describe("OssSetupView", () => {
  it("sends people to sign in when the install made an account", () => {
    continueWith("Continue with an account");
    expect(h.navigate).toHaveBeenCalledWith("/auth/jwt/login");
  });

  it("sends people to sign up while there is no account", () => {
    continueWith("Continue without one");
    expect(h.navigate).toHaveBeenCalledWith("/auth/jwt/register");
  });

  it("sends a signed-in operator to the app", () => {
    h.authenticated = true;
    continueWith("Continue with an account");
    expect(h.navigate).toHaveBeenCalledWith("/dashboard");
  });

  it("redirects logged-out visitors away from /setup once an owner account exists", () => {
    h.accountExists = true;
    render(<OssSetupView />);
    expect(h.lastRedirect).toBe("/auth/jwt/login");
  });

  it("redirects signed-in users away from /setup once an owner account exists", () => {
    h.accountExists = true;
    h.authenticated = true;
    render(<OssSetupView />);
    expect(h.lastRedirect).toBe("/dashboard");
  });
});
