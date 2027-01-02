import React, { useContext } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import {
  authProtocols,
  openSocketWithToken,
} from "src/components/websocket/open-authenticated-socket";
import SOSLoginPage from "src/pages/SOSLoginPage";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";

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

const TOKEN = "synthetic-access";

const CURRENT_ORG_USER = {
  id: "user-1",
  email: "user@example.com",
  organization: {
    id: "org-current",
    name: "Current org",
    display_name: "Current org",
  },
  organization_role: "Owner",
  org_level: 15,
  default_workspace_id: "ws-current",
  default_workspace_name: "Current workspace",
};

// The shared axios instance rejects with the response body plus its status as
// `statusCode` (src/utils/axios.js).
const refusal = (code, detail) => ({
  status: false,
  type: "permission_error",
  code,
  detail,
  message: detail,
  result: detail,
  statusCode: 403,
  transportCode: "ERR_BAD_REQUEST",
});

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

// What the organization and workspace providers set up for a tab that pinned
// org-saved and one of its workspaces.
function pinSavedSelection() {
  sessionStorage.setItem("organizationId", "org-saved");
  sessionStorage.setItem("organizationName", "Saved org");
  sessionStorage.setItem("workspaceId", "ws-saved");
  sessionStorage.setItem("workspaceOrgId", "org-saved");
  axios.defaults.headers.common["X-Organization-Id"] = "org-saved";
  axios.defaults.headers.common["X-Workspace-Id"] = "ws-saved";
}

describe("AuthProvider start-up read", () => {
  beforeEach(() => {
    axios.get.mockReset();
    axios.post.mockReset();
    axios.defaults.headers.common = {};
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("accessToken", TOKEN);
  });

  it("opens the user's current organization when the saved one is unavailable", async () => {
    pinSavedSelection();
    axios.get
      .mockRejectedValueOnce(
        refusal(
          "tenant_selection_unavailable",
          "Access denied to this organization",
        ),
      )
      .mockResolvedValueOnce({ data: CURRENT_ORG_USER });

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(getAuth().authenticated).toBe(true);
    expect(getAuth().user.organization.id).toBe("org-current");
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get.mock.calls[0][1].headers).toEqual({
      Authorization: `Bearer ${TOKEN}`,
      "X-Organization-Id": "org-saved",
    });
    expect(axios.get.mock.calls[1][1].headers).toEqual({
      Authorization: `Bearer ${TOKEN}`,
    });
    // The tab is now pinned to the current organization; the saved
    // workspace, which belonged to the unavailable one, is gone.
    expect(sessionStorage.getItem("organizationId")).toBe("org-current");
    expect(sessionStorage.getItem("organizationName")).toBe("Current org");
    expect(sessionStorage.getItem("workspaceId")).toBeNull();
    expect(sessionStorage.getItem("workspaceOrgId")).toBeNull();
    expect(axios.defaults.headers.common["X-Organization-Id"]).toBe(
      "org-current",
    );
    expect(axios.defaults.headers.common).not.toHaveProperty("X-Workspace-Id");
    // Still signed in with the same session.
    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
  });

  it("does not ask again when the saved organization is refused for another reason", async () => {
    pinSavedSelection();
    axios.get.mockRejectedValue(
      refusal(
        "permission_denied",
        "You do not have permission to perform this action.",
      ),
    );

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(getAuth().authenticated).toBe(false);
    expect(sessionStorage.getItem("organizationId")).toBe("org-saved");
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-saved");
  });

  it("reads the session stored now when another sign-in replaced it during the read", async () => {
    const nextUser = { ...CURRENT_ORG_USER, id: "user-2" };
    axios.get
      .mockImplementationOnce(async () => {
        localStorage.setItem("accessToken", "next-access");
        return { data: { ...CURRENT_ORG_USER, id: "user-1" } };
      })
      .mockResolvedValueOnce({ data: nextUser });

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get.mock.calls[1][1].headers.Authorization).toBe(
      "Bearer next-access",
    );
    expect(getAuth().user.id).toBe("user-2");
    expect(getAuth().user.accessToken).toBe("next-access");
    // The earlier session's token is never written back over the new one.
    expect(localStorage.getItem("accessToken")).toBe("next-access");
  });

  it("shows the tab signed out when the session ended during the read", async () => {
    axios.get.mockImplementationOnce(async () => {
      localStorage.removeItem("accessToken");
      return { data: CURRENT_ORG_USER };
    });

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(getAuth().authenticated).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
  });
});

describe("AuthProvider names the tab's account in socket offers", () => {
  const ORG_LESS_USER = {
    id: "user-org-less",
    email: "org-less@example.com",
    organization: null,
    requires_org_setup: true,
  };

  beforeEach(() => {
    axios.get.mockReset();
    axios.post.mockReset();
    axios.defaults.headers.common = {};
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("accessToken", TOKEN);
    // The tab was signed in to another account before.
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");
  });

  it.each([
    ["with an organization", CURRENT_ORG_USER],
    ["without an organization", ORG_LESS_USER],
  ])(
    "offers the signed-in account %s, never the earlier one",
    async (_, user) => {
      axios.get.mockResolvedValueOnce({
        data: user,
        headers: { "x-fi-ws-auth-uid": "1" },
      });

      const getAuth = renderProvider();
      await waitFor(() => expect(getAuth().loading).toBe(false));

      expect(getAuth().user.id).toBe(user.id);
      expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBe(user.id);
      expect(authProtocols("token")).toEqual([
        "fi.auth.v1",
        "bearer.token",
        `uid.${user.id}`,
      ]);
    },
  );

  it("offers no account once the stored session is refused", async () => {
    axios.get.mockRejectedValueOnce({ statusCode: 401 });

    const getAuth = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));

    expect(getAuth().authenticated).toBe(false);
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    expect(authProtocols("token")).toEqual(["fi.auth.v1", "bearer.token"]);
  });
});

describe("A support login in a tab that already shows an account", () => {
  const SUPPORT_USER = {
    ...CURRENT_ORG_USER,
    id: "support-user",
    email: "support@example.com",
  };
  let opened;

  beforeEach(() => {
    axios.get.mockReset();
    axios.post.mockReset();
    axios.defaults.headers.common = {};
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("accessToken", TOKEN);
    opened = [];
    vi.stubGlobal(
      "WebSocket",
      class {
        constructor(url, protocols) {
          this.url = url;
          this.protocols = protocols;
          opened.push(this);
        }

        close() {}
      },
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("names the support session's account in a waiting socket's offer, never the earlier one", async () => {
    // The /sos page redeems its one-time code for the support session's token.
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve({
          ok: true,
          status: 200,
          json: () => Promise.resolve({ access: "support-access" }),
        }),
      ),
    );
    let answerSupportRead;
    axios.get
      .mockResolvedValueOnce({
        data: CURRENT_ORG_USER,
        headers: { "x-fi-ws-auth-uid": "1" },
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answerSupportRead = () =>
              resolve({
                data: SUPPORT_USER,
                headers: { "x-fi-ws-auth-uid": "1" },
              });
          }),
      );
    const queryClient = new QueryClient();
    let auth;
    const Capture = () => {
      auth = useContext(AuthContext);
      return null;
    };
    const tree = (supportLogin) => (
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <Capture />
          {supportLogin ? (
            <MemoryRouter
              initialEntries={["/sos?code=one-time-code-0123456789abcdefghijk"]}
            >
              <SOSLoginPage />
            </MemoryRouter>
          ) : null}
        </AuthProvider>
      </QueryClientProvider>
    );

    // The tab shows its own account first.
    const view = render(tree(false));
    await waitFor(() => expect(auth.user?.id).toBe("user-1"));
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBe("user-1");

    // The support login stores its token, forgets the earlier account and
    // reads the support session; a socket opened meanwhile waits.
    view.rerender(tree(true));
    await waitFor(() =>
      expect(localStorage.getItem("accessToken")).toBe("support-access"),
    );
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    const socket = openSocketWithToken(
      "ws://test/ws/connect/",
      "support-access",
    );
    expect(opened).toHaveLength(0);

    await act(async () => {
      answerSupportRead();
    });
    await waitFor(() => expect(auth.user?.id).toBe("support-user"));
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBe("support-user");

    // The waiting socket opens with the support session's account.
    await waitFor(() => expect(opened).toHaveLength(1));
    expect(opened[0].protocols).toEqual([
      "fi.auth.v1",
      "bearer.support-access",
      "uid.support-user",
    ]);
    socket.close();
  });
});
