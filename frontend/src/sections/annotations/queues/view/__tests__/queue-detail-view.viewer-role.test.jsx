import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import QueueDetailView from "../queue-detail-view";

const mocks = vi.hoisted(() => ({
  role: "Viewer",
  queueStatus: "draft",
  viewerRoles: ["manager"],
  removeCalled: vi.fn(),
  lastTableOnRemove: undefined,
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
    useNavigate: () => vi.fn(),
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
    user: { id: "viewer-mgr-1", email: "viewer@example.com" },
    role: mocks.role,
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
  annotateKeys: { nextItem: (...args) => ["next-item", ...args] },
  annotationQueueKeys: {
    all: ["annotation-queues"],
    detail: (...args) => ["annotation-queue-detail", ...args],
    progress: (...args) => ["annotation-queue-progress", ...args],
  },
  queueItemKeys: { all: ["queue-items"] },
  useAnnotationQueueDetail: () => ({
    data: {
      id: "queue-1",
      name: "Viewer Manager Queue",
      status: mocks.queueStatus,
      viewer_role: mocks.viewerRoles[0],
      viewer_roles: mocks.viewerRoles,
      annotators: [
        {
          user_id: "viewer-mgr-1",
          role: "manager",
          roles: ["manager"],
          name: "Viewer Manager",
          email: "viewer@example.com",
        },
      ],
    },
  }),
  useQueueItems: () => ({
    data: {
      count: 1,
      results: [
        {
          id: "item-1",
          status: "pending",
          source_type: "trace",
          review_status: "pending_review",
          assigned_users: [],
        },
      ],
    },
    isLoading: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
  }),
  useQueueProgress: () => ({ data: { total: 1, skipped: 0 } }),
  useRemoveQueueItem: () => ({ mutate: mocks.removeCalled }),
  useBulkRemoveQueueItems: () => ({ mutate: vi.fn(), isPending: false }),
  useBulkReviewItems: () => ({ mutate: vi.fn(), isPending: false }),
  useAssignQueueItems: () => ({ mutate: vi.fn(), isPending: false }),
  useDownloadAnnotationQueueExport: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateAnnotationQueueStatus: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../items/queue-items-table", () => ({
  default: ({ onSelectToggle, onRemove }) => {
    mocks.lastTableOnRemove = onRemove;
    return (
      <div>
        <button type="button" onClick={() => onSelectToggle("item-1")}>
          Select Item 1
        </button>
      </div>
    );
  },
}));

vi.mock("../queue-settings-tab", () => ({ default: () => null }));
vi.mock("../queue-analytics-tab", () => ({ default: () => null }));
vi.mock("../queue-agreement-tab", () => ({ default: () => null }));
vi.mock("../automation-rules-tab", () => ({ default: () => null }));
vi.mock("../../items/add-items-dialog", () => ({ default: () => null }));
vi.mock("../../items/remove-items-dialog", () => ({ default: () => null }));
vi.mock("../export-to-dataset-dialog", () => ({ default: () => null }));
vi.mock("../../items/queue-items-empty", () => ({ default: () => null }));

describe("QueueDetailView workspace write gating for Viewer with queue Manager role", () => {
  beforeEach(() => {
    mocks.role = "Viewer";
    mocks.queueStatus = "draft";
    mocks.viewerRoles = ["manager"];
    mocks.lastTableOnRemove = undefined;
  });

  it("disables workspace-write actions and hides Settings and Rules for a workspace Viewer while keeping Assign and Download", async () => {
    const user = userEvent.setup();
    render(<QueueDetailView />);

    expect(screen.getByRole("button", { name: /activate/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /add items/i })).toBeDisabled();
    expect(screen.queryByRole("tab", { name: /^settings$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /^rules$/i })).not.toBeInTheDocument();
    expect(mocks.lastTableOnRemove).toBeUndefined();

    // Selecting an item still exposes Assign Selected, while Remove Selected is disabled.
    await user.click(screen.getByRole("button", { name: "Select Item 1" }));
    expect(screen.getByRole("button", { name: /assign selected/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /remove selected/i })).toBeDisabled();

    // Export menu still exposes Download, while Export to Dataset is disabled.
    await user.click(screen.getByRole("button", { name: /^export$/i }));
    expect(screen.getByRole("menuitem", { name: /download/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /export to dataset/i })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("keeps all manager controls visible for a workspace Member with queue Manager role", async () => {
    mocks.role = "Member";
    const user = userEvent.setup();
    render(<QueueDetailView />);

    expect(screen.getByRole("button", { name: /activate/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /add items/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^settings$/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^rules$/i })).toBeInTheDocument();
    expect(typeof mocks.lastTableOnRemove).toBe("function");

    await user.click(screen.getByRole("button", { name: "Select Item 1" }));
    expect(screen.getByRole("button", { name: /assign selected/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /remove selected/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^export$/i }));
    expect(screen.getByRole("menuitem", { name: /export to dataset/i })).toBeInTheDocument();
  });
});
