import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "src/components/snackbar";
import QueueDetailView from "../queue-detail-view";

const mocks = vi.hoisted(() => ({
  assignItems: vi.fn(),
  bulkRemove: vi.fn(),
  assignPending: false,
  annotators: null,
  assignedUsers: [],
  isDefaultQueue: false,
  queueMode: "standard",
  navigate: vi.fn(),
  viewerRoles: ["manager"],
  workspaceRole: undefined,
  queueStatus: "active",
  noItems: false,
  updateStatus: vi.fn(),
  queryClient: {
    removeQueries: vi.fn(),
    invalidateQueries: vi.fn(),
  },
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useParams: () => ({ queueId: "queue-1" }),
    useNavigate: () => mocks.navigate,
  };
});

vi.mock("@tanstack/react-query", async () => {
  const actual = await vi.importActual("@tanstack/react-query");
  return {
    ...actual,
    useQueryClient: () => mocks.queryClient,
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "manager-1", email: "manager@example.com" },
    role: mocks.workspaceRole,
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  annotateKeys: {
    nextItem: (...args) => ["next-item", ...args],
  },
  annotationQueueKeys: {
    all: ["annotation-queues"],
    detail: (...args) => ["annotation-queue-detail", ...args],
    progress: (...args) => ["annotation-queue-progress", ...args],
  },
  queueItemKeys: {
    all: (...args) => ["queue-items", ...args],
  },
  useAnnotationQueueDetail: () => ({
    data: {
      id: "queue-1",
      name: "Bulk Queue",
      mode: mocks.queueMode,
      status: mocks.queueStatus,
      auto_assign: false,
      is_default: mocks.isDefaultQueue,
      viewer_role: mocks.viewerRoles[0] ?? null,
      viewer_roles: mocks.viewerRoles,
      annotators: mocks.annotators ?? [
        {
          user_id: "manager-1",
          role: "manager",
          roles: ["manager"],
          name: "Manager",
          email: "manager@example.com",
        },
        {
          user_id: "annotator-1",
          role: "annotator",
          roles: ["annotator"],
          name: "Alice",
          email: "alice@example.com",
        },
        {
          user_id: "annotator-2",
          role: "annotator",
          roles: ["annotator"],
          name: "Bob",
          email: "bob@example.com",
        },
      ],
    },
  }),
  useQueueItems: () => ({
    data: mocks.noItems
      ? { results: [], count: 0 }
      : {
          results: [
            {
              id: "item-1",
              status: "pending",
              review_status: "pending_review",
              source_type: "trace",
              assigned_users: mocks.assignedUsers,
              created_at: "2026-01-01T00:00:00Z",
            },
          ],
          count: 1,
        },
    isLoading: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
  }),
  useQueueProgress: () => ({
    data: { total: 1, skipped: 0 },
  }),
  useRemoveQueueItem: () => ({ mutate: vi.fn() }),
  useQueueRemovalCounts: () => ({
    data: { removed: 1, answers_removed: 3, answers_kept: 0 },
    isError: false,
    isFetching: false,
  }),
  useBulkRemoveQueueItems: () => ({
    mutate: mocks.bulkRemove,
    isPending: false,
  }),
  useBulkReviewItems: () => ({ mutate: vi.fn(), isPending: false }),
  useAssignQueueItems: () => ({
    mutate: mocks.assignItems,
    isPending: mocks.assignPending,
  }),
  useDownloadAnnotationQueueExport: () => ({
    mutate: vi.fn(),
    isPending: false,
  }),
  useUpdateAnnotationQueueStatus: () => ({
    mutate: mocks.updateStatus,
    isPending: false,
  }),
}));

vi.mock("../../items/queue-items-table", () => ({
  default: ({
    data,
    onItemClick,
    onSelectToggle,
    onAddedSortChange,
    canManageItems,
  }) => (
    <div>
      <button type="button" onClick={() => onItemClick(data[0])}>
        Open first item
      </button>
      {canManageItems && <button type="button">Remove item</button>}
      <label htmlFor="select-item-1">Item 1</label>
      <input
        id="select-item-1"
        type="checkbox"
        onChange={() => onSelectToggle("item-1")}
      />
      <button
        type="button"
        onClick={() => onAddedSortChange?.("asc")}
      >
        Sort Added Asc
      </button>
    </div>
  ),
}));

vi.mock("../../items/add-items-dialog", () => ({
  default: () => null,
}));

vi.mock("../export-to-dataset-dialog", () => ({
  default: ({ open }) => (open ? <p>Export dialog</p> : null),
}));

vi.mock("../queue-settings-tab", () => ({
  default: () => null,
}));

vi.mock("../queue-analytics-tab", () => ({
  default: () => null,
}));

vi.mock("../pairwise-results-summary", () => ({
  default: () => <div data-testid="pairwise-results" />,
}));

vi.mock("../queue-agreement-tab", () => ({
  default: ({ canViewSubmissions }) => (
    <div
      data-testid="agreement-tab"
      data-can-view-submissions={String(canViewSubmissions)}
    />
  ),
}));

vi.mock("../automation-rules-tab", () => ({
  default: () => null,
}));

describe("QueueDetailView item click for a viewer who is not a manager", () => {
  const someoneElse = {
    id: "annotator-1",
    name: "Alice",
    email: "alice@example.com",
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.annotators = [];
    mocks.assignedUsers = [];
    mocks.isDefaultQueue = false;
    mocks.viewerRoles = ["annotator"];
  });

  const openFirstItem = async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);
    await user.click(screen.getByRole("button", { name: "Open first item" }));
  };

  it("opens an unassigned item of a default queue for an annotator", async () => {
    mocks.isDefaultQueue = true;

    await openFirstItem();

    expect(mocks.navigate).toHaveBeenCalledTimes(1);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/annotations/queues/queue-1/annotate?itemId=item-1&mode=annotate",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it.each([
    ["an unassigned item of a queue that is not default", false, true, []],
    ["a default queue item held by someone else", true, true, [someoneElse]],
    ["a default queue item when they have no queue role", true, false, []],
  ])("refuses %s", async (_case, isDefault, isAnnotator, assignedUsers) => {
    mocks.isDefaultQueue = isDefault;
    mocks.viewerRoles = isAnnotator ? ["annotator"] : [];
    mocks.assignedUsers = assignedUsers;

    await openFirstItem();

    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "You cannot annotate items that are not assigned to you",
      { variant: "warning" },
    );
    expect(mocks.navigate).not.toHaveBeenCalled();
  });
});

describe("QueueDetailView of a pairwise queue", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.annotators = [];
    mocks.assignedUsers = [];
    mocks.isDefaultQueue = false;
    mocks.viewerRoles = ["manager"];
    mocks.queueMode = "pairwise";
  });
  afterEach(() => {
    mocks.queueMode = "standard";
  });

  const tabs = () =>
    screen.getAllByRole("tab").map((tab) => tab.textContent.trim());

  it("adds pairs and shows the votes beside the usual tabs", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    expect(screen.getByRole("button", { name: "Add pair" })).toBeVisible();
    expect(tabs()).toEqual([
      "Items",
      "Settings",
      "Analytics",
      "Agreement",
      "Rules",
    ]);
    await user.click(screen.getByRole("tab", { name: "Analytics" }));
    expect(screen.getByTestId("pairwise-results")).toBeInTheDocument();
  });

  it("does not ask for the votes when the viewer has no role in the queue", async () => {
    const user = userEvent.setup();
    mocks.viewerRoles = [];
    render(<QueueDetailView />);

    await user.click(screen.getByRole("tab", { name: "Analytics" }));

    expect(screen.queryByTestId("pairwise-results")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add pair" })).toBeNull();
  });

  it("changes nothing for an ordinary queue", async () => {
    const user = userEvent.setup();
    mocks.queueMode = "standard";
    render(<QueueDetailView />);

    expect(screen.getByRole("button", { name: "Add Items" })).toBeVisible();
    expect(tabs()).toEqual([
      "Items",
      "Settings",
      "Analytics",
      "Agreement",
      "Rules",
    ]);
    await user.click(screen.getByRole("tab", { name: "Analytics" }));
    expect(screen.queryByTestId("pairwise-results")).toBeNull();
  });
});

describe("QueueDetailView tabs while the viewer's role is still loading", () => {
  const selected = () => screen.getByRole("tab", { selected: true });

  it("keeps the chosen tab when the manager's tabs come in", async () => {
    vi.clearAllMocks();
    mocks.annotators = [];
    mocks.viewerRoles = [];
    const user = userEvent.setup();
    const { rerender } = render(<QueueDetailView />);
    expect(screen.queryByRole("tab", { name: "Settings" })).toBeNull();
    await user.click(screen.getByRole("tab", { name: "Analytics" }));

    mocks.viewerRoles = ["manager"];
    rerender(<QueueDetailView />);
    expect(screen.getByRole("tab", { name: "Settings" })).toBeInTheDocument();
    expect(selected()).toHaveTextContent("Analytics");

    // Without the role, a manager's tab falls back to the items.
    await user.click(screen.getByRole("tab", { name: "Settings" }));
    expect(selected()).toHaveTextContent("Settings");
    mocks.viewerRoles = ["annotator"];
    rerender(<QueueDetailView />);
    expect(selected()).toHaveTextContent("Items");
  });
});

describe("QueueDetailView export to a dataset", () => {
  const REASON =
    "Viewers can't add items to a dataset. Ask a workspace admin for Member access.";
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.annotators = [];
    mocks.viewerRoles = ["manager"];
  });
  afterEach(() => {
    mocks.workspaceRole = undefined;
  });

  const openMenu = async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);
    await user.click(screen.getByRole("button", { name: "Export" }));
    return {
      user,
      toDataset: screen.getByRole("menuitem", { name: "Export to Dataset" }),
    };
  };

  // The queue role does not count: the server asks for workspace write access.
  it.each(["workspace_viewer", "Viewer"])(
    "is off for %s, who can still download",
    async (role) => {
      mocks.workspaceRole = role;
      const { toDataset } = await openMenu();
      expect(toDataset).toHaveAttribute("aria-disabled", "true");
      expect(screen.getByLabelText(REASON)).toContainElement(toDataset);
      expect(
        screen.getByRole("menuitem", { name: "Download" }),
      ).not.toHaveAttribute("aria-disabled");
    },
  );

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "opens for %s",
    async (role) => {
      mocks.workspaceRole = role;
      const { user, toDataset } = await openMenu();
      await user.click(toDataset);
      expect(screen.getByText("Export dialog")).toBeInTheDocument();
    },
  );
});

// A default queue can hold a manager row for a workspace viewer. The server
// takes assign and bulk-review from the queue role alone; activating the queue
// and adding or removing its items need workspace write access.
describe("QueueDetailView for a queue manager, by workspace role", () => {
  const ADD =
    "Viewers can't add items to a queue. Ask a workspace admin for Member access.";
  const REMOVE =
    "Viewers can't remove items from a queue. Ask a workspace admin for Member access.";
  const ACTIVATE =
    "Viewers can't change a queue. Ask a workspace admin for Member access.";
  const button = (name) => screen.getByRole("button", { name });

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.annotators = null;
    mocks.assignPending = false;
    mocks.viewerRoles = ["manager"];
    mocks.queueStatus = "paused";
  });
  afterEach(() => {
    mocks.workspaceRole = undefined;
    mocks.queueStatus = "active";
    mocks.noItems = false;
  });

  it.each(["workspace_viewer", "Viewer"])(
    "keeps for %s only what the server takes from the queue role",
    async (role) => {
      mocks.workspaceRole = role;
      const user = userEvent.setup();
      render(<QueueDetailView />);
      await user.click(screen.getByLabelText("Item 1"));

      [
        ["Activate", ACTIVATE],
        ["Add Items", ADD],
        ["Remove Selected (1)", REMOVE],
      ].forEach(([name, reason]) => {
        expect(button(name)).toBeDisabled();
        expect(screen.getByLabelText(reason)).toContainElement(button(name));
      });
      expect(screen.queryByRole("button", { name: "Remove item" })).toBeNull();
      expect(button("Assign Selected (1)")).toBeEnabled();
      expect(button("Approve Selected (1)")).toBeEnabled();
    },
  );

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "takes nothing from %s",
    async (role) => {
      mocks.workspaceRole = role;
      const user = userEvent.setup();
      render(<QueueDetailView />);
      await user.click(screen.getByLabelText("Item 1"));

      ["Add Items", "Remove Selected (1)", "Remove item"].forEach((name) =>
        expect(button(name)).toBeEnabled(),
      );
      await user.click(button("Activate"));
      expect(mocks.updateStatus).toHaveBeenCalledWith({
        id: "queue-1",
        status: "active",
      });
    },
  );

  it.each([
    ["workspace_viewer", false],
    ["workspace_member", true],
    [undefined, true],
  ])("offers Add Items in an empty queue to %s: %s", (role, offered) => {
    mocks.workspaceRole = role;
    mocks.noItems = true;
    render(<QueueDetailView />);

    expect(screen.getByText("No items in this queue")).toBeInTheDocument();
    expect(button("Add Items").disabled).toBe(!offered);
    expect(Boolean(screen.queryByLabelText(ADD))).toBe(!offered);
  });
});

describe("QueueDetailView bulk assignment", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.assignPending = false;
    mocks.annotators = null;
    mocks.assignedUsers = [];
    mocks.isDefaultQueue = false;
    mocks.viewerRoles = ["manager"];
    mocks.assignItems.mockImplementation((_payload, options) => {
      options?.onSuccess?.();
    });
  });

  const openBulkAssignDialog = async (user) => {
    await user.click(screen.getByLabelText("Item 1"));
    await user.click(
      screen.getByRole("button", { name: /assign selected \(1\)/i }),
    );
    return screen.getByRole("dialog");
  };

  it("selects or clears every annotator from the bulk assignment dialog", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    const dialog = within(await openBulkAssignDialog(user));
    const alice = dialog.getByLabelText("Alice");
    const bob = dialog.getByLabelText("Bob");
    expect(alice).not.toBeChecked();
    expect(bob).not.toBeChecked();

    await user.click(dialog.getByRole("button", { name: /^select all$/i }));
    expect(alice).toBeChecked();
    expect(bob).toBeChecked();

    await user.click(dialog.getByRole("button", { name: /^deselect all$/i }));
    expect(alice).not.toBeChecked();
    expect(bob).not.toBeChecked();

    await user.click(dialog.getByRole("button", { name: /^select all$/i }));
    await user.click(dialog.getByRole("button", { name: /^select none$/i }));
    expect(alice).not.toBeChecked();
    expect(bob).not.toBeChecked();
    expect(dialog.getByRole("button", { name: /^select all$/i })).toBeVisible();

    await user.click(bob);
    await user.click(dialog.getByRole("button", { name: /^select all$/i }));
    await user.click(dialog.getByRole("button", { name: /^assign$/i }));

    expect(mocks.assignItems).toHaveBeenCalledTimes(1);
    expect(mocks.assignItems.mock.calls[0][0].userIds).toEqual(
      expect.arrayContaining(["annotator-1", "annotator-2"]),
    );
    expect(mocks.assignItems.mock.calls[0][0].userIds).toHaveLength(2);
  });

  it("disables the select all, deselect all and select none controls while assigning", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<QueueDetailView />);
    const dialog = () => within(screen.getByRole("dialog"));

    await openBulkAssignDialog(user);

    mocks.assignPending = true;
    rerender(<QueueDetailView />);

    expect(
      dialog().getByRole("button", { name: /^select all$/i }),
    ).toBeDisabled();
    expect(
      dialog().getByRole("button", { name: /^select none$/i }),
    ).toBeDisabled();

    // Once every annotator is selected the toggle reads Deselect All; an
    // in-flight request has to lock that state down too, not just the empty one.
    mocks.assignPending = false;
    rerender(<QueueDetailView />);
    await user.click(dialog().getByRole("button", { name: /^select all$/i }));
    expect(
      dialog().getByRole("button", { name: /^deselect all$/i }),
    ).toBeEnabled();

    mocks.assignPending = true;
    rerender(<QueueDetailView />);

    expect(
      dialog().getByRole("button", { name: /^deselect all$/i }),
    ).toBeDisabled();
    expect(
      dialog().getByRole("button", { name: /^select none$/i }),
    ).toBeDisabled();
  });

  it("flips the toggle when every annotator is checked by hand", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    const dialog = within(await openBulkAssignDialog(user));
    const alice = dialog.getByLabelText("Alice");
    const bob = dialog.getByLabelText("Bob");

    await user.click(alice);
    expect(dialog.getByRole("button", { name: /^select all$/i })).toBeVisible();

    await user.click(bob);
    expect(
      dialog.getByRole("button", { name: /^deselect all$/i }),
    ).toBeVisible();

    await user.click(bob);
    expect(dialog.getByRole("button", { name: /^select all$/i })).toBeVisible();
  });

  it("hides the select all and select none controls for a single annotator", async () => {
    mocks.annotators = [
      {
        user_id: "manager-1",
        role: "manager",
        roles: ["manager"],
        name: "Manager",
        email: "manager@example.com",
      },
      {
        user_id: "annotator-1",
        role: "annotator",
        roles: ["annotator"],
        name: "Alice",
        email: "alice@example.com",
      },
    ];
    const user = userEvent.setup();
    render(<QueueDetailView />);

    const dialog = within(await openBulkAssignDialog(user));
    expect(dialog.getByLabelText("Alice")).toBeInTheDocument();
    expect(
      dialog.queryByRole("button", { name: /^select all$/i }),
    ).not.toBeInTheDocument();
    expect(
      dialog.queryByRole("button", { name: /^select none$/i }),
    ).not.toBeInTheDocument();
  });

  it("lets managers assign selected items to annotators in one request", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    await user.click(screen.getByLabelText("Item 1"));
    expect(
      screen.getByRole("button", { name: /assign selected \(1\)/i }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: /remove selected \(1\)/i }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: /approve selected \(1\)/i }),
    ).toBeVisible();

    await user.click(
      screen.getByRole("button", { name: /assign selected \(1\)/i }),
    );
    await user.click(screen.getByLabelText("Alice"));
    await user.click(screen.getByRole("button", { name: /^assign$/i }));

    expect(mocks.assignItems).toHaveBeenCalledWith(
      {
        queueId: "queue-1",
        itemIds: ["item-1"],
        userIds: ["annotator-1"],
        action: "set",
        assignees: expect.arrayContaining([
          expect.objectContaining({
            user_id: "annotator-1",
            name: "Alice",
          }),
        ]),
      },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  describe("when annotators leave the queue while the dialog is open", () => {
    const managerMember = {
      user_id: "manager-1",
      role: "manager",
      roles: ["manager"],
      name: "Manager",
      email: "manager@example.com",
    };
    const annotatorMember = (userId, name) => ({
      user_id: userId,
      role: "annotator",
      roles: ["annotator"],
      name,
      email: `${name.toLowerCase()}@example.com`,
    });
    const alice = annotatorMember("annotator-1", "Alice");
    const bob = annotatorMember("annotator-2", "Bob");
    const carol = annotatorMember("annotator-3", "Carol");

    const dialog = () => within(screen.getByRole("dialog"));
    const assignButton = () =>
      dialog().getByRole("button", { name: /^assign$/i });
    const warning = () => dialog().queryByText(/no longer in this queue/i);
    const sentPayload = () => mocks.assignItems.mock.calls[0][0];

    it("assigns only the chosen annotators who are still in the queue", async () => {
      const user = userEvent.setup();
      const { rerender } = render(<QueueDetailView />);

      await openBulkAssignDialog(user);
      await user.click(dialog().getByLabelText("Alice"));
      await user.click(dialog().getByLabelText("Bob"));

      mocks.annotators = [managerMember, alice];
      rerender(<QueueDetailView />);

      expect(dialog().queryByLabelText("Bob")).not.toBeInTheDocument();
      expect(warning()).not.toBeInTheDocument();
      expect(assignButton()).toBeEnabled();
      await user.click(assignButton());

      expect(mocks.assignItems).toHaveBeenCalledTimes(1);
      expect(sentPayload().userIds).toEqual(["annotator-1"]);
      expect(sentPayload().action).toBe("set");
    });

    it("waits for a fresh choice when no chosen annotator is left", async () => {
      const user = userEvent.setup();
      const { rerender } = render(<QueueDetailView />);

      await openBulkAssignDialog(user);
      await user.click(dialog().getByLabelText("Bob"));

      mocks.annotators = [managerMember, alice];
      rerender(<QueueDetailView />);

      expect(assignButton()).toBeDisabled();
      expect(warning()).toBeVisible();

      await user.click(dialog().getByLabelText("Alice"));
      expect(warning()).not.toBeInTheDocument();
      expect(assignButton()).toBeEnabled();
      await user.click(assignButton());

      expect(mocks.assignItems).toHaveBeenCalledTimes(1);
      expect(sentPayload().userIds).toEqual(["annotator-1"]);
    });

    it("still clears the assignment when the user then selects none", async () => {
      mocks.annotators = [managerMember, alice, bob, carol];
      const user = userEvent.setup();
      const { rerender } = render(<QueueDetailView />);

      await openBulkAssignDialog(user);
      await user.click(dialog().getByLabelText("Carol"));

      mocks.annotators = [managerMember, alice, bob];
      rerender(<QueueDetailView />);
      expect(assignButton()).toBeDisabled();
      expect(warning()).toBeVisible();

      await user.click(
        dialog().getByRole("button", { name: /^select none$/i }),
      );
      expect(warning()).not.toBeInTheDocument();
      expect(assignButton()).toBeEnabled();
      await user.click(assignButton());

      expect(mocks.assignItems).toHaveBeenCalledTimes(1);
      expect(sentPayload().userIds).toEqual([]);
      expect(sentPayload().action).toBe("set");
    });

    it("drops the departed choice when the user ticks then unticks a remaining annotator", async () => {
      const user = userEvent.setup();
      const { rerender } = render(<QueueDetailView />);

      await openBulkAssignDialog(user);
      await user.click(dialog().getByLabelText("Bob"));

      mocks.annotators = [managerMember, alice];
      rerender(<QueueDetailView />);

      await user.click(dialog().getByLabelText("Alice"));
      await user.click(dialog().getByLabelText("Alice"));
      expect(warning()).not.toBeInTheDocument();
      expect(assignButton()).toBeEnabled();
      await user.click(assignButton());

      expect(mocks.assignItems).toHaveBeenCalledTimes(1);
      expect(sentPayload().userIds).toEqual([]);
    });
  });

  it("returns from settings to the queue item list without leaving the queue", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    await user.click(screen.getByRole("tab", { name: /settings/i }));
    await user.click(
      screen.getByRole("button", { name: /back to queue items/i }),
    );

    expect(screen.getByLabelText("Item 1")).toBeVisible();
    expect(mocks.navigate).not.toHaveBeenCalled();
  });

  it.each([
    [["manager"], "true"],
    [["reviewer", "annotator"], "true"],
    [["reviewer"], "true"],
    [["annotator"], "false"],
  ])(
    "tells the Agreement tab whether viewer roles %j can view submissions",
    async (roles, expected) => {
      mocks.viewerRoles = roles;
      const user = userEvent.setup();
      render(<QueueDetailView />);

      await user.click(screen.getByRole("tab", { name: /agreement/i }));

      expect(screen.getByTestId("agreement-tab")).toHaveAttribute(
        "data-can-view-submissions",
        expected,
      );
    },
  );

  it("clears selected items when the Added sort changes", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    await user.click(screen.getByLabelText("Item 1"));
    expect(
      screen.getByRole("button", { name: /remove selected \(1\)/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /assign selected \(1\)/i }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Sort Added Asc" }));

    expect(
      screen.queryByRole("button", { name: /remove selected/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /assign selected/i }),
    ).not.toBeInTheDocument();
    expect(mocks.bulkRemove).not.toHaveBeenCalled();
  });

  it("clears selected items when a single filter changes", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    await user.click(screen.getByLabelText("Item 1"));
    expect(
      screen.getByRole("button", { name: /remove selected \(1\)/i }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /my items/i }));

    expect(
      screen.queryByRole("button", { name: /remove selected/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /assign selected/i }),
    ).not.toBeInTheDocument();
  });

  it("clears selected items when the Item Status multi-filter changes", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    await user.click(screen.getByLabelText("Item 1"));
    expect(
      screen.getByRole("button", { name: /remove selected \(1\)/i }),
    ).toBeInTheDocument();

    await user.click(screen.getByPlaceholderText("All Item Statuses"));
    await user.click(screen.getByRole("menuitem", { name: /completed/i }));

    expect(
      screen.queryByRole("button", { name: /remove selected/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /assign selected/i }),
    ).not.toBeInTheDocument();
  });

  it("asks before it removes the selected items, and says how many answers go", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    await user.click(screen.getByLabelText("Item 1"));
    const removeSelected = screen.getByRole("button", {
      name: /remove selected \(1\)/i,
    });
    await user.click(removeSelected);

    const dialog = screen.getByRole("dialog", { name: "Remove Item" });
    expect(dialog).toHaveTextContent(
      "3 answers given in this queue are deleted with the item.",
    );
    expect(mocks.bulkRemove).not.toHaveBeenCalled();
    const remove = within(dialog).getByRole("button", { name: "Remove" });
    fireEvent.click(remove);
    // The second click of a double click, while the dialog fades out.
    expect(remove).toBeInTheDocument();
    fireEvent.click(remove);

    expect(mocks.bulkRemove).toHaveBeenCalledTimes(1);
    expect(mocks.bulkRemove).toHaveBeenCalledWith(
      { queueId: "queue-1", itemIds: ["item-1"] },
      expect.any(Object),
    );
  });
});
