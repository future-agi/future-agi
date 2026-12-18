import React from "react";
import PropTypes from "prop-types";
import Popover from "@mui/material/Popover";
import userEvent from "@testing-library/user-event";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The account menu is an MUI Popover (a modal with a focus trap) and the
// workspace list opens beside it in a portaled flyout. A mouse choice must
// reach the server: the flyout must not lose the trap's focus fight, close,
// and abort the switch on unmount (AUTH-E2E-002, OBS-E2E-007, OBS-E2E-009).

const h = vi.hoisted(() => ({
  switchCalls: [],
  writeSessionWorkspace: vi.fn(),
  nextPromise: null,
}));
vi.mock("src/utils/axios", () => ({
  default: {
    post: (url, body, config) => {
      let resolve;
      let reject;
      const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
      });
      h.switchCalls.push({
        url,
        body,
        headers: config?.headers,
        signal: config?.signal,
        resolve,
        reject,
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
  readSessionWorkspace: () => ({}),
  writeSessionWorkspace: h.writeSessionWorkspace,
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

function AccountMenu({ timeoutRef: externalTimeoutRef = null }) {
  const internalTimeoutRef = React.useRef(null);
  const timeoutRef = externalTimeoutRef || internalTimeoutRef;
  const [open, setOpen] = React.useState(true);
  const [row, setRow] = React.useState(null);
  return (
    <>
      <Popover open anchorEl={document.body}>
        <div ref={setRow} data-testid="popover-row">
          Workspace A
        </div>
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
  timeoutRef: PropTypes.shape({ current: PropTypes.any }),
};

describe("SelectWorkspace inside the account menu", () => {
  beforeEach(() => {
    h.switchCalls.length = 0;
    h.writeSessionWorkspace.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("sends the switch for a mouse choice and keeps it in flight", async () => {
    render(<AccountMenu />);
    await userEvent.setup().click(await screen.findByText("Workspace B"));

    expect(h.switchCalls).toHaveLength(1);
    expect(h.switchCalls[0].url).toBe("/accounts/workspace/switch/");
    expect(h.switchCalls[0].body).toEqual({
      old_workspace_id: "ws-a",
      new_workspace_id: "ws-b",
    });
    // The destination is the request's workspace (AUTH-E2E-002 requestScope).
    expect(h.switchCalls[0].headers).toEqual({ "X-Workspace-Id": "ws-b" });
    expect(h.switchCalls[0].signal.aborted).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Switching to Workspace B",
    );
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

  it("survives disabled-row blur back to the Popover and pointerLeave while switching, then applies the choice", async () => {
    const assignSpy = vi.fn();
    const originalLocation = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...originalLocation, assign: assignSpy },
    });

    try {
      render(<AccountMenu />);
      const panel = await screen.findByRole("group", { name: "Workspaces" });
      await userEvent.setup().click(await screen.findByText("Workspace B"));

      expect(h.switchCalls).toHaveLength(1);
      // Real Chromium blurs a focused button when it becomes disabled, and
      // Popover's FocusTrap pulls focus back into the parent Popover.
      fireEvent.blur(panel, {
        relatedTarget: screen.getByTestId("popover-row"),
      });
      fireEvent.pointerLeave(panel, { pointerType: "mouse" });

      expect(h.switchCalls[0].signal.aborted).toBe(false);
      expect(screen.getByRole("status")).toHaveTextContent(
        "Switching to Workspace B",
      );

      await act(async () => {
        h.switchCalls[0].resolve({
          data: {
            workspace: {
              id: "ws-b",
              name: "ws-b",
              display_name: "Workspace B",
            },
            user_role: "Workspace Member",
          },
        });
      });

      await waitFor(() => {
        expect(h.writeSessionWorkspace).toHaveBeenCalledWith(
          expect.objectContaining({
            id: "ws-b",
            displayName: "Workspace B",
          }),
        );
      });
      expect(assignSpy).toHaveBeenCalledWith("/dashboard/develop");
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: originalLocation,
      });
    }
  });

  it("cancels a pending hover-leave close timeout when a workspace is clicked", async () => {
    const timeoutRef = { current: null };
    const closeSpy = vi.fn();
    render(<AccountMenu timeoutRef={timeoutRef} />);
    timeoutRef.current = setTimeout(closeSpy, 50);

    await userEvent.setup().click(await screen.findByText("Workspace B"));
    await new Promise((r) => setTimeout(r, 80));

    expect(closeSpy).not.toHaveBeenCalled();
    expect(h.switchCalls).toHaveLength(1);
    expect(h.switchCalls[0].signal.aborted).toBe(false);
  });

  it("re-enables blur-close if the workspace switch fails", async () => {
    render(<AccountMenu />);
    const panel = await screen.findByRole("group", { name: "Workspaces" });
    await userEvent.setup().click(await screen.findByText("Workspace B"));

    await act(async () => {
      h.switchCalls[0].reject(new Error("network failed"));
    });

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Couldn't switch workspaces.",
      );
    });

    fireEvent.blur(panel, { relatedTarget: screen.getByTestId("popover-row") });
    await waitFor(() => {
      expect(
        screen.queryByRole("group", { name: "Workspaces" }),
      ).not.toBeInTheDocument();
    });
  });

  it("keeps the blur guard active if a second click occurs while a switch is already in flight", async () => {
    render(<AccountMenu />);
    const panel = await screen.findByRole("group", { name: "Workspaces" });
    const rowB = await screen.findByText("Workspace B");
    await userEvent.setup().click(rowB);

    expect(h.switchCalls).toHaveLength(1);
    // Simulate a duplicate click hitting the handler while the first switch is pending.
    fireEvent.click(rowB);
    fireEvent.blur(panel, { relatedTarget: screen.getByTestId("popover-row") });

    expect(h.switchCalls).toHaveLength(1);
    expect(h.switchCalls[0].signal.aborted).toBe(false);
    expect(
      screen.getByRole("group", { name: "Workspaces" }),
    ).toBeInTheDocument();
  });
});
