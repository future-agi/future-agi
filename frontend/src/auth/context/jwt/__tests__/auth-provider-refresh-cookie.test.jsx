import React, { useContext } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";
import { hasRefreshCredential } from "../utils";

const { appAxios, packageGet } = vi.hoisted(() => ({
  appAxios: {
    get: vi.fn(),
    post: vi.fn(),
    defaults: { headers: { common: {} } },
  },
  packageGet: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: appAxios,
  endpoints: {
    auth: {
      me: "/accounts/user-info/",
      logout: "/accounts/logout/",
      register: "/accounts/register/",
    },
  },
}));

// login() reads the signed-in user with the plain axios package.
vi.mock("axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: packageGet } };
});

const USER = {
  id: "user-1",
  email: "user@example.com",
  remember_me: true,
  organization: { id: "org-1", name: "Org", display_name: "Org" },
  organization_role: "Owner",
  org_level: 15,
  default_workspace_id: "ws-1",
  default_workspace_name: "Workspace",
};

function renderProvider() {
  const queryClient = new QueryClient();
  let auth;
  const Capture = () => {
    auth = useContext(AuthContext);
    return null;
  };
  render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <Capture />
      </AuthProvider>
    </QueryClientProvider>,
  );
  return () => auth;
}

const storedValues = () =>
  Object.keys(localStorage).map((key) => localStorage.getItem(key));

// After sign-in no refresh token is readable by scripts: the API keeps it in
// its HttpOnly cookie (OME-1712).
describe("AuthProvider refresh token storage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    packageGet.mockResolvedValue({ data: USER });
  });

  it("writes no refresh token to localStorage after sign-in", async () => {
    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    await act(() =>
      getAuth().login({ status: 200, data: { access: "synthetic-access" } }),
    );

    expect(getAuth().authenticated).toBe(true);
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(localStorage.getItem("accessToken")).toBe("synthetic-access");
    expect(hasRefreshCredential()).toBe(true);
  });

  it("never stores a refresh token a response still carries", async () => {
    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    await act(() =>
      getAuth().login({
        status: 200,
        data: { access: "synthetic-access", refresh: "synthetic-refresh" },
      }),
    );

    expect(storedValues()).not.toContain("synthetic-refresh");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(hasRefreshCredential()).toBe(false);
  });

  it("drops a refresh token the SOS page stored", async () => {
    localStorage.setItem("sosMode", "true");
    localStorage.setItem("refreshToken", "synthetic-sos-refresh");

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(localStorage.getItem("refreshToken")).toBeNull();
  });

  it("logs out with the cookie transport and keeps no credential", async () => {
    appAxios.post.mockResolvedValue({ status: 200, data: {} });
    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));
    await act(() =>
      getAuth().login({ status: 200, data: { access: "synthetic-access" } }),
    );

    await act(() => getAuth().logout());

    expect(appAxios.post).toHaveBeenCalledWith(
      "/accounts/logout/",
      {},
      expect.anything(),
    );
    expect(hasRefreshCredential()).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
  });
});
