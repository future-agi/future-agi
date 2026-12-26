import React from "react";
import PropTypes from "prop-types";
import Popover from "@mui/material/Popover";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The account menu is an MUI Popover (a modal with a focus trap) and the
// workspace list opens beside it in a portaled flyout. A mouse choice must
// reach the server and finish navigating: the flyout must not lose the trap's
// focus fight or close on a hover/pointer-leave timer while the switch is in
// flight, aborting the switch on unmount (AUTH-E2E-002, OBS-E2E-007, OBS-E2E-009).

const switchCalls = [];
const writeSessionWorkspaceMock = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: {
    post: (url, body, config) => {
      let resolveRequest;
      let rejectRequest;
      const promise = new Promise((resolve, reject) => {
        resolveRequest = resolve;
        rejectRequest = reject;
      });
      switchCalls.push({
        url,
        body,
        headers: config?.headers,
        signal: config?.signal,
        resolve: resolveRequest,
        reject: rejectRequest,
      });
      return promise;
    },
    defaults: { headers: { common: {} } },
  },
  endpoints: { workspaces: { switch: "/accounts/workspace/switch/" } },
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [
      { id: "ws-a", name: "Workspace A", user_ws_role: "Workspace Member" },
      { id: "ws-b", name: "Workspace B", user_ws_role: "Workspace Member" },
    ],
    fetchNextPage: vi.fn(),
    isPending: false,
    isFetchingNextPage: false,
    isError: false,
    isOrgUnavailable: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Workspace A",
    wsLevel: 1,
    updateWorkspaceName: vi.fn(),
  }),
  readSessionOrgId: () => "org-1",
  readSessionWorkspace: () => ({ orgId: "org-1" }),
  writeSessionWorkspace: (...args) => writeSessionWorkspaceMock(...args),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 1, currentOrganizationId: "org-1" }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));

const { default: SelectWorkspace } = await import("./SelectWorkspace");

function AccountMenu({ armHoverLeaveTimer = false }) {
  const timeoutRef = React.useRef(null);
  const [open, setOpen] = React.useState(true);
  const [row, setRow] = React.useState(null);

  React.useEffect(() => {
    if (!armHoverLeaveTimer || !row) return undefined;
    timeoutRef.current = setTimeout(() => setOpen(false), 100);
    return () => {
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
    };
  }, [armHoverLeaveTimer, row]);

  return (
    <>
      <Popover open anchorEl={document.body}>
        <div ref={setRow} data-testid="account-menu-anchor">Workspace A</div>
      </Popover>
      {row && (
        <SelectWorkspace
          open={open}
          anchorEl={row}
          setOpen={setOpen}
          ref={timeoutRef}
        />
      )}
    </>
  );
}

AccountMenu.propTypes = {
  armHoverLeaveTimer: PropTypes.bool,
};

describe("SelectWorkspace inside the account menu", () => {
  const originalLocation = window.location;
  let assignMock;

  beforeEach(() => {
    switchCalls.length = 0;
    writeSessionWorkspaceMock.mockReset();
    assignMock = vi.fn();
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...originalLocation, assign: assignMock },
    });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: originalLocation,
    });
  });

  it("sends the switch for a mouse choice and keeps it in flight", async () => {
    render(<AccountMenu />);
    await userEvent.setup().click(await screen.findByText("Workspace B"));

    expect(switchCalls).toHaveLength(1);
    expect(switchCalls[0].url).toBe("/accounts/workspace/switch/");
    expect(switchCalls[0].body).toEqual({
      old_workspace_id: "ws-a",
      new_workspace_id: "ws-b",
    });
    // The destination is the request's workspace (AUTH-E2E-002 requestScope).
    expect(switchCalls[0].headers).toEqual({ "X-Workspace-Id": "ws-b" });
    expect(switchCalls[0].signal.aborted).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Switching to Workspace B",
    );
  });

  it("cancels armed hover-leave timers and ignores pointerleave while switching so the POST is not aborted", async () => {
    render(<AccountMenu armHoverLeaveTimer />);
    const choice = await screen.findByText("Workspace B");
    await userEvent.setup().click(choice);

    const group = screen.getByRole("group", { name: "Workspaces" });
    fireEvent.pointerLeave(group.firstElementChild, { pointerType: "mouse" });

    // Wait past the 100ms hover-close delay used by WorkspaceSwitcher / SelectWorkspace.
    await new Promise((resolve) => setTimeout(resolve, 150));

    expect(switchCalls).toHaveLength(1);
    expect(switchCalls[0].signal.aborted).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Switching to Workspace B",
    );

    switchCalls[0].resolve({
      data: {
        workspace: {
          id: "ws-b",
          name: "Workspace B",
          display_name: "Workspace B",
        },
        user_role: "workspace_member",
      },
    });

    await waitFor(() => {
      expect(assignMock).toHaveBeenCalledWith("/dashboard/develop");
    });
    expect(writeSessionWorkspaceMock).toHaveBeenCalledWith(
      expect.objectContaining({ id: "ws-b", orgId: "org-1" }),
    );
  });

  it("keeps the flyout mounted across post-click blur into the parent popover until switch navigation runs", async () => {
    render(<AccountMenu />);
    await userEvent.setup().click(await screen.findByText("Workspace B"));

    // Simulate Chromium blurring the newly disabled row back to the parent Popover
    // after mouseup cleared pressing.current.
    const group = screen.getByRole("group", { name: "Workspaces" });
    fireEvent.blur(group, {
      relatedTarget: screen.getByTestId("account-menu-anchor"),
    });

    expect(switchCalls).toHaveLength(1);
    expect(switchCalls[0].signal.aborted).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Switching to Workspace B",
    );

    switchCalls[0].resolve({
      data: {
        workspace: {
          id: "ws-b",
          name: "Workspace B",
          display_name: "Workspace B",
        },
        user_role: "workspace_member",
      },
    });

    await waitFor(() => {
      expect(assignMock).toHaveBeenCalledWith("/dashboard/develop");
    });
    expect(writeSessionWorkspaceMock).toHaveBeenCalledWith(
      expect.objectContaining({ id: "ws-b", orgId: "org-1" }),
    );
  });

  it("still cancels an in-flight switch when the user explicitly presses Escape", async () => {
    render(<AccountMenu />);
    await userEvent.setup().click(await screen.findByText("Workspace B"));

    const group = screen.getByRole("group", { name: "Workspaces" });
    fireEvent.keyDown(group, { key: "Escape" });

    await waitFor(() => {
      expect(screen.queryByRole("group", { name: "Workspaces" })).toBeNull();
    });
    expect(switchCalls[0].signal.aborted).toBe(true);
  });
});
