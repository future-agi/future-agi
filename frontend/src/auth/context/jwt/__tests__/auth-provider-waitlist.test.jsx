import React, { useContext } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render, waitFor, act } from "src/utils/test-utils";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post, get, defaults: { headers: { common: {} } } },
  endpoints: {
    auth: {
      me: "/accounts/user-info/",
      logout: "/accounts/logout/",
      register: "/accounts/register/",
    },
  },
}));

const BASE_USER = {
  id: "u-1",
  email: "dev@example.com",
  waitlist_status: "waitlisted",
  profiling_step: "role",
};

function renderProvider() {
  let auth;
  const Capture = () => {
    auth = useContext(AuthContext);
    return null;
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AuthProvider>
        <Capture />
      </AuthProvider>
    </QueryClientProvider>,
  );
  return () => auth;
}

async function renderSignedIn() {
  localStorage.setItem("accessToken", "token-1");
  get.mockResolvedValueOnce({ data: BASE_USER });
  const getAuth = renderProvider();
  await waitFor(() => expect(getAuth().authenticated).toBe(true));
  return getAuth;
}

describe("AuthProvider refreshUser", () => {
  beforeEach(() => {
    post.mockReset();
    get.mockReset();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("merges the fresh waitlist fields into the user", async () => {
    const getAuth = await renderSignedIn();
    get.mockResolvedValueOnce({
      data: {
        ...BASE_USER,
        waitlist_status: "granted",
        profiling_step: "done",
      },
    });

    let data;
    await act(async () => {
      data = await getAuth().refreshUser();
    });

    expect(get).toHaveBeenLastCalledWith("/accounts/user-info/");
    expect(data.waitlist_status).toBe("granted");
    expect(getAuth().user).toMatchObject({
      id: "u-1",
      waitlist_status: "granted",
      profiling_step: "done",
      accessToken: "token-1",
    });
  });

  it("keeps the user signed in when the refresh fails", async () => {
    const getAuth = await renderSignedIn();
    get.mockRejectedValueOnce({ transportCode: "ERR_NETWORK" });

    await act(async () => {
      await expect(getAuth().refreshUser()).rejects.toEqual({
        transportCode: "ERR_NETWORK",
      });
    });

    expect(getAuth().user).not.toBeNull();
    expect(getAuth().user).toMatchObject({
      waitlist_status: "waitlisted",
      profiling_step: "role",
    });
    expect(getAuth().authenticated).toBe(true);
  });

  it("does not revive a user who signed out while it was in flight", async () => {
    const getAuth = await renderSignedIn();
    let resolveRefresh;
    get.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveRefresh = resolve;
      }),
    );
    post.mockResolvedValue({ status: 200, data: {} });

    let pending;
    act(() => {
      pending = getAuth().refreshUser();
    });
    await act(() => getAuth().logout());
    await act(async () => {
      resolveRefresh({ data: BASE_USER });
      await pending;
    });

    expect(getAuth().user).toBeNull();
    expect(getAuth().authenticated).toBe(false);
  });
});

describe("AuthProvider initialize with a waitlisted 403", () => {
  beforeEach(() => {
    get.mockReset();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("does not clear the session", async () => {
    localStorage.setItem("accessToken", "token-1");
    // The interceptor's rejection: the response body spread, no `config` key.
    get.mockRejectedValueOnce({
      status: false,
      type: "permission_error",
      code: "waitlisted",
      statusCode: 403,
    });

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(localStorage.getItem("accessToken")).toBe("token-1");
  });
});
