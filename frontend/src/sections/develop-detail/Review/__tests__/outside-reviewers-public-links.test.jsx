import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import OutsideReviewersSection from "../OutsideReviewersSection";

// Outside review links follow the workspace's public links switch: while it is
// off the section says why no link can be made, and Revoke stays.
const state = vi.hoisted(() => ({
  role: "workspace_member",
  sharing: null,
  invites: null,
  revoke: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/toast", () => ({ default: vi.fn() }));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  default: () => <button type="button">Copy link</button>,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: state.role }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws1" }),
}));
vi.mock("src/api/develop/dataset-access", () => ({
  useSharingPolicyQuery: () => ({ data: state.sharing }),
}));
vi.mock("src/api/develop/review", () => ({
  useResultExampleIds: () => ({ data: undefined }),
}));
vi.mock("src/api/develop/review-links", () => ({
  inviteKeys: { queue: (id) => ["invites", id] },
  approveInvite: vi.fn(),
  revokeInvite: state.revoke,
  sendInvites: vi.fn(),
  useQueueInvites: () => ({ data: state.invites }),
  useReviewLinkPolicy: () => ({ data: null }),
}));

const sharing = (over = {}) => ({
  workspace_id: "ws1",
  workspace_name: "Support Agents",
  public_links: true,
  can_edit: false,
  ...over,
});
const invites = (over = {}) => ({
  invites: [
    {
      id: "invite",
      email: "reviewer@example.test",
      status: "active",
      progress: { done: 0, total: 1 },
    },
  ],
  policy: { expiry_days: [1, 7], defaults: { expires_in_days: 7 } },
  sampling: { filters: [{ key: "all", label: "All items", count: 1 }] },
  can_invite: true,
  can_approve: false,
  ...over,
});
const show = () => render(<OutsideReviewersSection queueId="queue" />);
const createButton = () =>
  screen.queryByRole("button", { name: "Create review links" });

describe("Outside reviewers and the workspace's public links", () => {
  beforeEach(() => {
    state.role = "workspace_member";
    state.sharing = sharing();
    state.invites = invites();
    state.revoke.mockReset().mockResolvedValue({ revoked: true });
  });

  it("offers new links while public links are on", () => {
    show();
    expect(createButton()).toBeInTheDocument();
    expect(screen.queryByTestId("outside-reviewers-off")).toBeNull();
  });

  it("says why no link can be made while they are off, and still revokes", async () => {
    state.sharing = sharing({ public_links: false });
    state.invites = invites({ can_invite: false });
    show();

    expect(screen.getByTestId("outside-reviewers-off")).toHaveTextContent(
      "Public links are off for Support Agents, so no review link can be created or opened. A workspace admin can turn them on in Workspace settings › General",
    );
    expect(
      screen.getByRole("link", { name: "Workspace settings › General" }),
    ).toHaveAttribute("href", "/dashboard/settings/workspace/ws1/general");
    expect(createButton()).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    await waitFor(() =>
      expect(state.revoke).toHaveBeenCalledWith("queue", "invite"),
    );
  });

  it("tells an admin to turn them on", () => {
    state.sharing = sharing({ public_links: false, can_edit: true });
    state.invites = invites({ can_invite: false });
    show();
    expect(screen.getByTestId("outside-reviewers-off")).toHaveTextContent(
      "Turn them on in Workspace settings › General",
    );
  });

  it("stays absent for a viewer", () => {
    state.role = "workspace_viewer";
    state.sharing = sharing({ public_links: false });
    state.invites = invites({ can_invite: false });
    show();
    expect(screen.queryByTestId("outside-reviewers")).toBeNull();
  });
});
