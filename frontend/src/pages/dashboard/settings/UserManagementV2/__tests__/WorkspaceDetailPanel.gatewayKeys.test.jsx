/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import WorkspaceDetailPanel from "../WorkspaceDetailPanel";
import { LEVELS } from "../constant";

const h = vi.hoisted(() => ({
  auth: {},
  del: vi.fn(),
  snackbar: vi.fn(),
  memberRemoveUrl: "/accounts/organization/members/remove/",
}));

vi.mock("src/utils/axios", () => ({
  default: { delete: h.del, post: vi.fn() },
  endpoints: { rbac: { memberRemove: h.memberRemoveUrl } },
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => h.auth }));
vi.mock("notistack", () => ({ enqueueSnackbar: h.snackbar }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) =>
    React.cloneElement(children, { "aria-label": title }),
}));

// A row of MemberListItemSerializer in accounts/serializers/rbac.py.
const member = {
  id: "00000000-0000-4000-8000-000000000101",
  name: "Sam Rivera",
  email: "sam.rivera@example.test",
  org_level: LEVELS.VIEWER,
  org_role: "Viewer",
  ws_level: LEVELS.WORKSPACE_VIEWER,
  ws_role: "Workspace Viewer",
  workspaces: [
    {
      workspace_id: "00000000-0000-4000-8000-0000000000a1",
      workspace_name: "Default",
      ws_level: LEVELS.WORKSPACE_VIEWER,
      ws_role: "Workspace Viewer",
    },
  ],
  status: "Active",
  created_at: "2026-12-01T00:00:00Z",
  type: "member",
};
const KEYS_WARNING =
  /Any organization API keys this person created are permanently disabled and their AI Gateway keys in this organization stop working immediately, so replace them first\./;

async function openRemoval(orgLevel) {
  h.auth = { orgLevel, user: { email: "actor@example.test" } };
  render(<WorkspaceDetailPanel data={member} />);
  const user = userEvent.setup();
  await user.click(
    screen.getByRole("button", { name: "Remove from workspace" }),
  );
  await screen.findByText(/This is the user's only workspace\./);
  return user;
}

describe("Workspace panel: removing a member from their only workspace", () => {
  beforeEach(() => vi.clearAllMocks());

  it("warns an organization Admin and names the revoked gateway keys", async () => {
    // MemberRemoveAPIView's success answer in accounts/views/rbac_views.py.
    h.del.mockResolvedValue({
      data: {
        status: true,
        result: {
          message: "Member removed from organization.",
          user_id: member.id,
          created_gateway_keys: [
            {
              id: "00000000-0000-4000-8000-000000000201",
              name: "Billing service",
            },
          ],
        },
      },
    });
    const user = await openRemoval(LEVELS.ADMIN);
    expect(screen.getByText(KEYS_WARNING)).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Remove" }));

    await waitFor(() =>
      expect(h.snackbar).toHaveBeenCalledWith(
        "Member removed from organization. AI Gateway keys that no longer work: Billing service",
        { variant: "success", persist: true },
      ),
    );
    expect(h.del).toHaveBeenCalledWith(h.memberRemoveUrl, {
      data: { user_id: member.id },
    });
  });

  it("does not warn someone below Admin, whose removal revokes no keys", async () => {
    await openRemoval(LEVELS.MEMBER);
    expect(screen.queryByText(KEYS_WARNING)).toBeNull();
  });
});

describe("Workspace panel under the table (no AG Grid licence)", () => {
  beforeEach(() => {
    h.auth = {
      orgLevel: LEVELS.OWNER,
      user: { email: "actor@example.test" },
    };
  });
  const whose = "Sam Rivera (sam.rivera@example.test)";

  it("says whose access it shows", () => {
    render(<WorkspaceDetailPanel data={member} belowGrid />);
    expect(screen.getByText(whose)).toBeVisible();
  });

  it("says it for a person without a workspace too", () => {
    render(
      <WorkspaceDetailPanel data={{ ...member, workspaces: [] }} belowGrid />,
    );
    expect(screen.getByText(whose)).toBeVisible();
  });

  it("does not repeat the name under the person's own row", () => {
    render(<WorkspaceDetailPanel data={member} />);
    expect(screen.queryByText(whose)).toBeNull();
  });
});
