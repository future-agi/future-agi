import React from "react";
import { describe, it, expect, beforeEach, vi } from "vitest";
import { renderHook, act } from "@testing-library/react";

// Review comment 7 on PR #2000: the org-switch branch re-points the stored
// workspace at the new org, which makes readSessionWorkspaceForOrg accept it.
// The previous org's workspaceRole / wsLevel must not ride along.

const h = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: {
    defaults: { headers: { common: {} } },
    get: vi.fn(),
    post: h.post,
  },
  endpoints: {
    organizations: {
      switch: "/organizations/switch/",
      list: "/organizations/",
    },
  },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
// No authenticated user, so the seeding effect stays out of the way. Mutable
// so a test can keep auth loading, which also keeps the provider from clearing
// the tab's organization on mount.
const auth = vi.hoisted(() => ({ current: null }));
const SIGNED_OUT = { user: null, authenticated: false, loading: false };
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => auth.current,
}));

import axios from "src/utils/axios";
import { OrganizationProvider, useOrganization } from "../OrganizationContext";

const ORG_A = "org-aaaa";
const ORG_B = "org-bbbb";

const wrapper = ({ children }) => (
  <OrganizationProvider>{children}</OrganizationProvider>
);

beforeEach(() => {
  sessionStorage.clear();
  h.post.mockReset();
  auth.current = SIGNED_OUT;
  axios.defaults.headers.common = {};
  // the switch ends in a hard reload; jsdom cannot navigate
  Object.defineProperty(window, "location", {
    writable: true,
    value: { assign: vi.fn(), href: "http://localhost/" },
  });
});

const seedOrgAWorkspace = () => {
  sessionStorage.setItem("organizationId", ORG_A);
  sessionStorage.setItem("workspaceId", "ws-a");
  sessionStorage.setItem("workspaceName", "A workspace");
  sessionStorage.setItem("workspaceDisplayName", "A workspace");
  sessionStorage.setItem("workspaceRole", "Owner");
  sessionStorage.setItem("wsLevel", "15");
  sessionStorage.setItem("workspaceOrgId", ORG_A);
};

describe("switchOrganization — workspace permissions do not survive the switch", () => {
  it("replaces the workspace role with the new org's and drops the stale level", async () => {
    seedOrgAWorkspace();
    h.post.mockResolvedValue({
      data: {
        result: {
          organization: { id: ORG_B, name: "B", display_name: "B" },
          org_role: "Member",
          org_level: 3,
          workspace_role: "workspace_member",
          workspace: {
            id: "ws-b",
            name: "B workspace",
            display_name: "B workspace",
          },
        },
      },
    });

    const { result } = renderHook(() => useOrganization(), { wrapper });
    await act(async () => {
      await result.current.switchOrganization(ORG_B);
    });

    expect(sessionStorage.getItem("workspaceOrgId")).toBe(ORG_B);
    expect(sessionStorage.getItem("workspaceRole")).toBe("workspace_member");
    // No ws_level in the switch payload — better absent than org A's 15.
    expect(sessionStorage.getItem("wsLevel")).toBe(null);
  });

  it("clears the workspace role when the new org supplies none", async () => {
    seedOrgAWorkspace();
    h.post.mockResolvedValue({
      data: {
        result: {
          organization: { id: ORG_B, name: "B", display_name: "B" },
          org_role: null,
          org_level: null,
          workspace_role: null,
          workspace: {
            id: "ws-b",
            name: "B workspace",
            display_name: "B workspace",
          },
        },
      },
    });

    const { result } = renderHook(() => useOrganization(), { wrapper });
    await act(async () => {
      await result.current.switchOrganization(ORG_B);
    });

    expect(sessionStorage.getItem("workspaceOrgId")).toBe(ORG_B);
    expect(sessionStorage.getItem("workspaceRole")).toBe(null);
    expect(sessionStorage.getItem("wsLevel")).toBe(null);
  });

  it("still clears everything when the new org has no workspace", async () => {
    seedOrgAWorkspace();
    h.post.mockResolvedValue({
      data: {
        result: {
          organization: { id: ORG_B, name: "B", display_name: "B" },
          org_role: "Member",
          org_level: 3,
        },
      },
    });

    const { result } = renderHook(() => useOrganization(), { wrapper });
    await act(async () => {
      await result.current.switchOrganization(ORG_B);
    });

    ["workspaceId", "workspaceRole", "wsLevel", "workspaceOrgId"].forEach((k) =>
      expect(sessionStorage.getItem(k)).toBe(null),
    );
  });
});

describe("switchOrganization — the request names the destination", () => {
  beforeEach(() => {
    // Auth still loading: the provider neither seeds nor clears the tab's
    // organization, so its pinned org A and the defaults stay in place.
    auth.current = { user: null, authenticated: false, loading: true };
    seedOrgAWorkspace();
    // What the workspace provider sets for org A's workspace.
    axios.defaults.headers.common["X-Workspace-Id"] = "ws-a";
  });

  it("sends the destination as the request's organization and no workspace", async () => {
    let defaultsWhenAsked = null;
    h.post.mockImplementation(async () => {
      defaultsWhenAsked = { ...axios.defaults.headers.common };
      return {
        data: {
          result: {
            organization: { id: ORG_B, name: "B", display_name: "B" },
            org_role: "Member",
            org_level: 3,
            workspace_role: "workspace_member",
            workspace: {
              id: "ws-b",
              name: "B workspace",
              display_name: "B workspace",
            },
          },
        },
      };
    });

    const { result } = renderHook(() => useOrganization(), { wrapper });
    await act(async () => {
      await result.current.switchOrganization(ORG_B);
    });

    // null keeps the tab's default workspace header (org A's) off this
    // request; the axios tests show that such a header is not sent.
    expect(h.post).toHaveBeenCalledWith(
      "/organizations/switch/",
      { organization_id: ORG_B },
      { headers: { "X-Organization-Id": ORG_B, "X-Workspace-Id": null } },
    );
    // The tab's defaults still named org A while the switch was asked...
    expect(defaultsWhenAsked).toMatchObject({
      "X-Organization-Id": ORG_A,
      "X-Workspace-Id": "ws-a",
    });
    // ...and name org B and its workspace once it succeeded.
    expect(axios.defaults.headers.common).toMatchObject({
      "X-Organization-Id": ORG_B,
      "X-Workspace-Id": "ws-b",
    });
    expect(sessionStorage.getItem("organizationId")).toBe(ORG_B);
    expect(window.location.assign).toHaveBeenCalledWith("/dashboard/develop");
  });

  it("leaves the tab on its organization when the switch is refused", async () => {
    const refusal = {
      status: false,
      type: "permission_error",
      code: "tenant_selection_unavailable",
      detail: "Access denied to this organization",
      message: "Access denied to this organization",
      result: "Access denied to this organization",
      statusCode: 403,
    };
    h.post.mockRejectedValue(refusal);

    const { result } = renderHook(() => useOrganization(), { wrapper });
    await act(async () => {
      await expect(result.current.switchOrganization(ORG_B)).rejects.toBe(
        refusal,
      );
    });

    expect(result.current.currentOrganizationId).toBe(ORG_A);
    expect(sessionStorage.getItem("organizationId")).toBe(ORG_A);
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-a");
    expect(sessionStorage.getItem("workspaceOrgId")).toBe(ORG_A);
    expect(sessionStorage.getItem("workspaceRole")).toBe("Owner");
    expect(sessionStorage.getItem("wsLevel")).toBe("15");
    expect(axios.defaults.headers.common).toMatchObject({
      "X-Organization-Id": ORG_A,
      "X-Workspace-Id": "ws-a",
    });
    expect(window.location.assign).not.toHaveBeenCalled();
  });
});
