/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import WorkspaceDetailPanel from "../WorkspaceDetailPanel";
import { getUserQueryOptions } from "../getUserQueryOptions";
import { LEVELS } from "../constant";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: h.get, post: h.post, delete: h.del },
  endpoints: {
    rbac: {
      memberList: "/accounts/organization/members/",
      memberRemove: "/accounts/organization/members/remove/",
      workspaceMemberRemove: (id) =>
        `/accounts/workspace/${id}/members/remove/`,
      workspaceMemberRoleUpdate: (id) =>
        `/accounts/workspace/${id}/members/role/`,
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    orgLevel: 15,
    user: { email: "owner@example.test" },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) =>
    React.cloneElement(children, { "aria-label": title }),
}));

const workspace = (id, name, level = LEVELS.WORKSPACE_VIEWER) => ({
  workspace_id: id,
  workspace_name: name,
  ws_level: level,
  ws_role:
    level === LEVELS.WORKSPACE_MEMBER ? "Workspace Member" : "Workspace Viewer",
});
const A = workspace("00000000-0000-4000-8000-0000000000a1", "Default");
const B = workspace("00000000-0000-4000-8000-0000000000b1", "Support");

// A row of MemberListItemSerializer in accounts/serializers/rbac.py.
const member = (workspaces) => ({
  id: "00000000-0000-4000-8000-000000000101",
  name: "Sam Rivera",
  email: "sam.rivera@example.test",
  org_level: LEVELS.VIEWER,
  org_role: "Viewer",
  workspaces,
  status: "Active",
  created_at: "2026-12-01T00:00:00Z",
  type: "member",
});

// MemberListAPIView's answer in accounts/views/rbac_views.py.
const list = (workspaces) => ({
  data: {
    status: true,
    result: { results: [member(workspaces)], total: 1, page: 1, limit: 20 },
  },
});

// The Members table: it draws a refresh from UserManagementV2's own read,
// which takes an answer up to 5 seconds old.
async function openPanel() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const read = async () => {
    const answer = await queryClient.fetchQuery(
      getUserQueryOptions(
        { pageNumber: 0, search: "", filterStatus: [], filterRole: [] },
        { staleTime: 5000 },
      ),
    );
    return answer.data.result.results[0];
  };
  const Table = () => {
    const [row, setRow] = React.useState(null);
    const [api] = React.useState(() => ({
      refreshServerSide: () => {
        read().then(setRow);
      },
    }));
    React.useEffect(() => {
      api.refreshServerSide();
    }, [api]);
    return row ? <WorkspaceDetailPanel data={row} api={api} /> : null;
  };
  render(<Table />, { queryClient });
  await screen.findByText("Support");
  return userEvent.setup();
}

describe("Workspace panel: the list after a change", () => {
  beforeEach(() => vi.clearAllMocks());

  it("drops a removed workspace at once, within the table's cache time", async () => {
    h.get.mockResolvedValueOnce(list([A, B])).mockResolvedValue(list([A]));
    h.del.mockResolvedValue({ data: { status: true, result: {} } });
    const user = await openPanel();

    const bins = screen.getAllByRole("button", {
      name: "Remove from workspace",
    });
    await user.click(bins[1]);

    await waitFor(() => expect(screen.queryByText("Support")).toBeNull());
    expect(screen.getByText("Default")).toBeVisible();
    expect(h.del).toHaveBeenCalledWith(
      `/accounts/workspace/${B.workspace_id}/members/remove/`,
      { data: { user_id: member([]).id } },
    );
    expect(h.get).toHaveBeenCalledTimes(2);
  });

  it("reads the list again after a workspace role change", async () => {
    h.get
      .mockResolvedValueOnce(list([A, B]))
      .mockResolvedValue(
        list([A, { ...B, ...workspace(B.workspace_id, "Support", 3) }]),
      );
    h.post.mockResolvedValue({ data: { status: true, result: {} } });
    const user = await openPanel();

    await user.click(screen.getAllByRole("combobox")[1]);
    await user.click(
      await screen.findByRole("option", { name: "Workspace Member" }),
    );

    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(2));
    expect(h.post).toHaveBeenCalledWith(
      `/accounts/workspace/${B.workspace_id}/members/role/`,
      { user_id: member([]).id, ws_level: LEVELS.WORKSPACE_MEMBER },
    );
  });
});
