import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AnnotateWorkspaceView from "../annotate/annotate-workspace-view";

const state = vi.hoisted(() => ({
  detail: null,
  detailError: null,
  queue: {
    status: "active",
    auto_assign: false,
    viewer_roles: ["annotator", "reviewer"],
    annotators: [],
  },
  user: { id: "user-1" },
  params: new URLSearchParams("itemId=item-1&mode=annotate"),
  skipMutate: vi.fn(),
  shortcuts: null,
  headerProps: null,
}));

vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ queueId: "queue-1" }),
  useNavigate: () => vi.fn(),
  useSearchParams: () => [state.params, vi.fn()],
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: state.user }),
}));
vi.mock("src/hooks/use-socket", () => ({
  useSocket: () => ({ addMessageListener: vi.fn(() => () => {}) }),
}));
vi.mock("src/api/annotation-queues/annotation-queues", async (original) => ({
  ...(await original()),
  useAnnotationQueueDetail: () => ({ data: state.queue }),
  useQueueProgress: () => ({}),
  useNextItem: () => ({}),
  useItemDiscussion: () => ({}),
  useAnnotateDetail: () => ({
    data: state.detail,
    error: state.detailError,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useSubmitAnnotations: () => ({ mutate: vi.fn(), isPending: false }),
  useCompleteItem: () => ({ mutate: vi.fn(), isPending: false }),
  useSkipItem: () => ({ mutate: state.skipMutate, isPending: false }),
  useReviewItem: () => ({ mutate: vi.fn(), isPending: false }),
  useAssignQueueItems: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../annotate/annotate-header", () => ({
  default: (props) => {
    state.headerProps = props;
    return null;
  },
}));
vi.mock("../annotate/annotate-footer", () => ({ default: () => null }));
vi.mock("../annotate/content-panel", () => ({ default: () => null }));
vi.mock("../annotate/discussion-panel", () => ({
  CollaborationDrawer: () => null,
}));
vi.mock("../annotate/annotation-history", () => ({ default: () => null }));
vi.mock("../annotate/use-keyboard-shortcuts", () => ({
  default: (handlers) => {
    state.shortcuts = handlers;
  },
}));
vi.mock("../annotate/resizable-split", () => ({
  default: ({ right }) => right,
}));

function mountWorkspace() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AnnotateWorkspaceView />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  state.detail = null;
  state.detailError = null;
  state.skipMutate.mockReset();
  state.shortcuts = null;
  state.headerProps = null;
});

describe("AnnotateWorkspaceView skip guards", () => {
  it("never calls skipItem from button or hotkey when item is reserved", () => {
    state.detailError = {
      statusCode: 409,
      code: "item_reserved",
      detail: "Item is reserved by another annotator.",
    };

    mountWorkspace();

    fireEvent.click(screen.getByRole("button", { name: "Skip to Next Item" }));
    state.shortcuts?.onSkip?.();

    expect(state.skipMutate).not.toHaveBeenCalled();
  });

  it("blocks skip hotkey and disables header skip for view-only reviewer", () => {
    state.detail = {
      item: {
        id: "item-1",
        status: "pending",
        assigned_to: "user-2",
        assigned_users: [{ id: "user-2", name: "Other Annotator" }],
      },
      queue: { name: "Queue", status: "active" },
      labels: [],
      annotations: [],
      progress: {},
    };

    mountWorkspace();

    expect(state.headerProps?.isSkipDisabled).toBe(true);
    state.shortcuts?.onSkip?.();
    expect(state.skipMutate).not.toHaveBeenCalled();
  });
});
