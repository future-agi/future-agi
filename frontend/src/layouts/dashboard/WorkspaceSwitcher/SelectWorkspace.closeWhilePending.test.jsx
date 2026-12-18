import React from "react";
import Popover from "@mui/material/Popover";
import userEvent from "@testing-library/user-event";
import { act, render, screen } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

// The flyout can close while the switch is in flight (the pointer or focus
// leaving it). The server has recorded the switch by then, so the reply must
// still reload the tab on the chosen workspace (OBS-E2E-007 on #12662), but
// only while it is the latest choice: a choice made in a reopened flyout wins.

// Each request's reply is released by hand. A reply ignores the abort, as a
// response already on its way would, so the tests check that only the latest
// choice is applied, not merely that the older request was aborted.
const replies = [];
const request = vi.fn(
  (id, oldId, landing, signal) =>
    new Promise((resolve) => {
      replies.push({ id, signal, reply: () => resolve({ id, landing }) });
    }),
);
const apply = vi.fn();
vi.mock("./workspaceChoice", async (importOriginal) => ({
  // The real latest-choice guard, shared by every flyout mount.
  ...(await importOriginal()),
  requestWorkspaceChoice: (...args) => request(...args),
  applyWorkspaceChoice: (...args) => apply(...args),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [
      { id: "ws-a", name: "Workspace A", user_ws_role: "Workspace Member" },
      { id: "ws-b", name: "Workspace B", user_ws_role: "Workspace Member" },
      { id: "ws-c", name: "Workspace C", user_ws_role: "Workspace Member" },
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
  beforeEach(() => {
    replies.length = 0;
    request.mockClear();
    apply.mockClear();
  });

  it("still applies the chosen workspace when the flyout closes first", async () => {
    const { rerender } = render(<AccountMenu flyoutOpen />);
    await userEvent.setup().click(await screen.findByText("Workspace B"));
    expect(replies).toHaveLength(1);

    rerender(<AccountMenu flyoutOpen={false} />);
    expect(screen.queryByText("Workspace B")).toBeNull();
    expect(replies[0].signal.aborted).toBe(false);

    await act(async () => replies[0].reply());
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply.mock.calls[0][0]).toMatchObject({ id: "ws-b" });
    expect(apply.mock.calls[0][1]).toBe("org-1");
  });

  it("never lets an older choice's late reply override a choice made in a reopened flyout", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<AccountMenu flyoutOpen />);
    await user.click(await screen.findByText("Workspace B"));

    // Close before B replies, reopen (a new flyout mount) and choose C.
    rerender(<AccountMenu flyoutOpen={false} />);
    rerender(<AccountMenu flyoutOpen />);
    await user.click(await screen.findByText("Workspace C"));
    expect(replies.map((r) => r.id)).toEqual(["ws-b", "ws-c"]);
    expect(replies[0].signal.aborted).toBe(true);

    // C replies first, then B's reply arrives last.
    await act(async () => replies[1].reply());
    await act(async () => replies[0].reply());
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply.mock.calls[0][0]).toMatchObject({ id: "ws-c" });
  });

  it("drops an older choice's reply that arrives before the newer one", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<AccountMenu flyoutOpen />);
    await user.click(await screen.findByText("Workspace B"));
    rerender(<AccountMenu flyoutOpen={false} />);
    rerender(<AccountMenu flyoutOpen />);
    await user.click(await screen.findByText("Workspace C"));

    await act(async () => replies[0].reply());
    expect(apply).not.toHaveBeenCalled();
    await act(async () => replies[1].reply());
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply.mock.calls[0][0]).toMatchObject({ id: "ws-c" });
  });
});
