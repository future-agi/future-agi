import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ auth: {} }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("../AllActionForm", () => ({
  default: ({ openActionForm }) => (
    <div data-testid="selected-member-action">{openActionForm.action}</div>
  ),
}));
vi.mock("src/components/iconify", () => ({
  default: React.forwardRef(function ActionIcon(_props, ref) {
    return <span ref={ref} data-testid="member-actions-trigger" />;
  }),
}));

import { ActionRender } from "../CellRender";
import ShowActionMenus, { getVisibleActionMenus } from "../ShowActionMenus";
import { LEVELS, wsActionMenusByStatus } from "../constant";

const renderActionRender = (data, { workspaceScope = true } = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ActionRender
        data={data}
        workspaceScope={workspaceScope}
        workspaceId="workspace-1"
      />
    </QueryClientProvider>,
  );
};

describe("Workspace Members: empty three-dot action menu guard", () => {
  beforeEach(() => {
    mocks.auth = {
      user: { id: "actor-1", email: "owner@example.test" },
      orgLevel: LEVELS.OWNER,
      wsLevel: LEVELS.WORKSPACE_ADMIN,
      effectiveLevel: LEVELS.OWNER,
    };
  });

  it("disables the three-dot menu and renders no blank popover when an Active workspace member has null org_level", () => {
    renderActionRender({
      id: "member-no-org-level",
      email: "new.member@example.test",
      status: "Active",
      type: "member",
      org_level: null,
      ws_level: LEVELS.WORKSPACE_MEMBER,
    });

    const trigger = screen.getByTestId("member-actions-trigger");
    fireEvent.click(trigger);

    expect(document.getElementById("action-popper")).toBeNull();
    expect(screen.queryByRole("presentation")).toBeNull();
  });

  it("disables the three-dot menu and renders no blank popover for Deactivated rows in workspace scope", () => {
    renderActionRender({
      id: "member-deactivated",
      email: "deactivated@example.test",
      status: "Deactivated",
      type: "member",
      org_level: LEVELS.MEMBER,
      ws_level: LEVELS.WORKSPACE_MEMBER,
    });

    const trigger = screen.getByTestId("member-actions-trigger");
    fireEvent.click(trigger);

    expect(document.getElementById("action-popper")).toBeNull();
  });

  it("returns null from ShowActionMenus when no menu items are visible for the row status", () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    try {
      render(
        <ShowActionMenus
          id="empty-action-popper"
          actionRef={{ current: anchor }}
          open
          onClose={() => {}}
          data={{ status: "Active" }}
          setOpenActionForm={() => {}}
          canEdit={false}
          canRemove={false}
          canResend
          canCancel={false}
          menusByStatus={wsActionMenusByStatus}
        />,
      );

      expect(document.getElementById("empty-action-popper")).toBeNull();
    } finally {
      anchor.remove();
    }
  });

  it("keeps Pending invite resend/cancel actions visible in workspace scope", () => {
    const visible = getVisibleActionMenus({
      status: "Pending",
      menusByStatus: wsActionMenusByStatus,
      canEdit: false,
      canRemove: false,
      canResend: true,
      canCancel: true,
    });
    expect(visible.map((m) => m.action)).toEqual([
      "resend-invite",
      "cancel-invite",
    ]);
  });
});
