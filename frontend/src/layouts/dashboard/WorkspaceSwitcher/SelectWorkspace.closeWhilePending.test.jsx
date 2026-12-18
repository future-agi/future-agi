import React from "react";
import Popover from "@mui/material/Popover";
import userEvent from "@testing-library/user-event";
import { act, render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";

// The flyout can close while the switch is in flight (the pointer or focus
// leaving it). The server has recorded the switch by then, so the reply must
// still reload the tab on the chosen workspace (OBS-E2E-007 on #12662).

let resolveSwitch;
const request = vi.fn(
  (id, oldId, landing, signal) =>
    new Promise((resolve, reject) => {
      resolveSwitch = () => resolve({ id, name: "Workspace B", landing });
      signal.addEventListener("abort", () => reject(new Error("aborted")));
    }),
);
const apply = vi.fn();
vi.mock("./workspaceChoice", () => ({
  requestWorkspaceChoice: (...args) => request(...args),
  applyWorkspaceChoice: (...args) => apply(...args),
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

function AccountMenu({ flyoutOpen }) {
  const timeoutRef = React.useRef(null);
  const [row, setRow] = React.useState(null);
  return (
    <>
      <Popover open anchorEl={document.body}>
        <div ref={setRow}>Workspace A</div>
      </Popover>
      {row && (
        <SelectWorkspace
          open={flyoutOpen}
          anchorEl={row}
          setOpen={() => {}}
          ref={timeoutRef}
        />
      )}
    </>
  );
}

describe("SelectWorkspace switch in flight", () => {
  it("still applies the chosen workspace when the flyout closes first", async () => {
    const { rerender } = render(<AccountMenu flyoutOpen />);
    await userEvent.setup().click(await screen.findByText("Workspace B"));
    expect(request).toHaveBeenCalledTimes(1);
    const signal = request.mock.calls[0][3];

    rerender(<AccountMenu flyoutOpen={false} />);
    expect(screen.queryByText("Workspace B")).toBeNull();
    expect(signal.aborted).toBe(false);

    await act(async () => resolveSwitch());
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply.mock.calls[0][0]).toMatchObject({ id: "ws-b" });
    expect(apply.mock.calls[0][1]).toBe("org-1");
  });
});
