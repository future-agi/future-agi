import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { AUTH_ACCOUNT_ID_KEY, AuthProvider } from "../auth-provider";

const axios = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  defaults: { headers: { common: {} } },
}));

vi.mock("src/utils/axios", () => ({
  default: axios,
  endpoints: {
    auth: {
      me: "/accounts/user-info/",
      logout: "/accounts/logout/",
      register: "/accounts/register/",
    },
  },
}));

describe("AuthProvider cross-tab opaque token account switch", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    axios.get.mockReset();
    axios.get.mockResolvedValue({
      data: {
        id: "user-a",
        email: "a@example.com",
        organization: {
          id: "org-1",
          name: "Org 1",
          display_name: "Org 1",
        },
        organization_role: "Owner",
        org_level: 15,
      },
      config: { headers: { Authorization: "Bearer gAAAAABopaque-fernet-token-user-a" } },
    });
  });

  afterEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  it("detects a different account signing in on another tab even with dotless opaque tokens", async () => {
    localStorage.setItem("accessToken", "gAAAAABopaque-fernet-token-user-a");

    const queryClient = new QueryClient();
    const clearSpy = vi.spyOn(queryClient, "clear");

    render(
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <div>App</div>
        </AuthProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBe("user-a");
      expect(localStorage.getItem(AUTH_ACCOUNT_ID_KEY)).toBe("user-a");
    });

    // Simulate another tab signing in as user-b with a dotless opaque token.
    act(() => {
      localStorage.setItem(AUTH_ACCOUNT_ID_KEY, "user-b");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: AUTH_ACCOUNT_ID_KEY,
          oldValue: "user-a",
          newValue: "user-b",
        }),
      );
    });

    expect(clearSpy).toHaveBeenCalled();
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    expect(sessionStorage.getItem("auth_error")).toContain("Another user");
  });
});
