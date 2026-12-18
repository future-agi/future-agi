import React from "react";
import Popover from "@mui/material/Popover";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";

// The account menu is an MUI Popover (a modal with a focus trap) and the
// workspace list opens beside it in a portaled flyout. A mouse choice must
// reach the server: the flyout must not lose the trap's focus fight, close,
// and abort the switch on unmount (AUTH-E2E-002, OBS-E2E-007, OBS-E2E-009).

const switchCalls = [];
vi.mock("src/utils/axios", () => ({
  default: {
    post: (url, body, config) => {
      switchCalls.push({
        url,
        body,
        headers: config?.headers,
        signal: config?.signal,
      });
      return new Promise(() => {});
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
  readSessionWorkspace: () => ({}),
  writeSessionWorkspace: vi.fn(),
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

function AccountMenu() {
  const timeoutRef = React.useRef(null);
  const [open, setOpen] = React.useState(true);
  const [row, setRow] = React.useState(null);
  return (
    <>
      <Popover open anchorEl={document.body}>
        <div ref={setRow}>Workspace A</div>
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

describe("SelectWorkspace inside the account menu", () => {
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

  it("moves focus into the flyout only for a keyboard choice", () => {
    // Chromium can leave a pressed row focused. Moving focus from it into
    // the portaled flyout starts the focus-trap fight that closes the flyout
    // and aborts the switch, so a mouse click (detail 1) must leave focus
    // where it is; a keyboard choice (detail 0) still moves it in. No
    // account menu here: this pins where the flyout puts focus.
    const timeoutRef = { current: null };
    const flyout = (
      <SelectWorkspace
        open
        anchorEl={document.body}
        setOpen={() => {}}
        ref={timeoutRef}
      />
    );

    switchCalls.length = 0;
    const mouse = render(flyout);
    const mouseRow = screen.getByText("Workspace B").closest("button");
    mouseRow.focus();
    fireEvent.click(mouseRow, { detail: 1 });
    expect(switchCalls).toHaveLength(1);
    expect(document.activeElement).toBe(mouseRow);
    mouse.unmount();

    switchCalls.length = 0;
    render(flyout);
    const keyRow = screen.getByText("Workspace B").closest("button");
    keyRow.focus();
    fireEvent.click(keyRow, { detail: 0 });
    expect(switchCalls).toHaveLength(1);
    expect(document.activeElement).not.toBe(keyRow);
    const group = screen.getByRole("group", { name: "Workspaces" });
    expect(group.contains(document.activeElement)).toBe(true);
  });

  it("cancels the anchor row's close timer when the mouse enters the flyout", () => {
    // Browsers fire the anchor's mouseleave after the flyout's pointerenter,
    // so the row's close timer can be armed after the flyout cleared it.
    vi.useFakeTimers();
    try {
      const setOpen = vi.fn();
      const timeoutRef = { current: null };
      render(
        <SelectWorkspace
          open
          anchorEl={document.body}
          setOpen={setOpen}
          ref={timeoutRef}
        />,
      );
      const group = screen.getByRole("group", { name: "Workspaces" });
      timeoutRef.current = setTimeout(() => setOpen(false), 100);
      fireEvent.mouseEnter(group.firstChild);
      expect(timeoutRef.current).toBeNull();
      vi.advanceTimersByTime(200);
      expect(setOpen).not.toHaveBeenCalledWith(false);
    } finally {
      vi.useRealTimers();
    }
  });
});
