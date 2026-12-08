import React, { useContext } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get, post: vi.fn(), defaults: { headers: { common: {} } } },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

const ME = "/accounts/user-info/";
const BEARER = "Bearer session-A";

const currentUser = {
  id: "user-1",
  email: "member@example.test",
  organization: { id: "org-current", name: "Current", display_name: "Current" },
  organization_role: "Member",
  org_level: 3,
};

function renderProvider() {
  const queryClient = new QueryClient();
  // An answer cached for the organization the tab was pinned to.
  queryClient.setQueryData(["projects"], [{ id: "project-left" }]);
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
  return { queryClient, getAuth: () => auth };
}

describe("AuthProvider start-up with a saved tab selection", () => {
  beforeEach(() => {
    get.mockReset();
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("accessToken", "session-A");
    // The tab is still pinned to an organization the user has since left.
    sessionStorage.setItem("organizationId", "org-left");
    sessionStorage.setItem("workspaceId", "ws-left");
  });

  it("opens the user's current organization when the saved one is unavailable", async () => {
    get
      .mockRejectedValueOnce({
        statusCode: 403,
        code: "tenant_selection_unavailable",
      })
      .mockResolvedValueOnce({ data: currentUser });
    const { queryClient, getAuth } = renderProvider();

    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(getAuth().authenticated).toBe(true);
    expect(getAuth().user).toMatchObject({
      id: "user-1",
      organization: { id: "org-current" },
    });
    expect(get).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenNthCalledWith(1, ME, {
      headers: { Authorization: BEARER, "X-Organization-Id": "org-left" },
    });
    expect(get).toHaveBeenNthCalledWith(2, ME, {
      headers: {
        Authorization: BEARER,
        "X-Organization-Id": null,
        "X-Workspace-Id": null,
      },
    });
    expect(sessionStorage.getItem("organizationId")).toBe("org-current");
    expect(sessionStorage.getItem("workspaceId")).toBeNull();
    expect(queryClient.getQueryData(["projects"])).toBeUndefined();
    expect(localStorage.getItem("accessToken")).toBe("session-A");
  });

  it("does not ask again when the saved organization is refused for another reason", async () => {
    get.mockRejectedValueOnce({ statusCode: 403, code: "permission_denied" });
    const { queryClient, getAuth } = renderProvider();

    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(getAuth().authenticated).toBe(false);
    expect(get).toHaveBeenCalledOnce();
    expect(sessionStorage.getItem("organizationId")).toBe("org-left");
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-left");
    expect(queryClient.getQueryData(["projects"])).toEqual([
      { id: "project-left" },
    ]);
  });
});
