import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AnnotateWorkspaceView from "../annotate/annotate-workspace-view";

const state = vi.hoisted(() => ({
  detail: null,
  queue: {
    status: "active",
    auto_assign: true,
    viewer_roles: ["annotator"],
    annotators: [],
  },
  user: { id: "user-1" },
  params: new URLSearchParams("itemId=item-1&mode=annotate"),
  submitMutate: vi.fn(),
  completeMutate: vi.fn(),
  navigate: vi.fn(),
  headerProps: null,
}));

vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ queueId: "queue-1" }),
  useNavigate: () => state.navigate,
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
    error: null,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useSubmitAnnotations: () => ({ mutate: state.submitMutate, isPending: false }),
  useCompleteItem: () => ({ mutate: state.completeMutate, isPending: false }),
  useSkipItem: () => ({ mutate: vi.fn(), isPending: false }),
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
  default: () => {},
}));
vi.mock("../annotate/resizable-split", () => ({
  default: ({ right }) => right,
}));

function makeDetail() {
  return {
    item: {
      id: "item-1",
      status: "pending",
    },
    queue: { name: "Queue", status: "active" },
    labels: [
      {
        label_id: "label-1",
        name: "Quality",
        type: "thumbs_up_down",
        allow_notes: false,
        settings: {},
      },
    ],
    annotations: [],
    progress: {},
  };
}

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
  state.detail = makeDetail();
  state.submitMutate.mockReset();
  state.completeMutate.mockReset();
  state.navigate.mockReset();
  state.headerProps = null;
});

describe("AnnotateWorkspaceView dirty state on submit", () => {
  it("keeps unsaved-changes guard active when submit fails", () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    state.submitMutate.mockImplementation((_payload, callbacks) => {
      callbacks?.onError?.(new Error("Network error"));
    });

    mountWorkspace();

    fireEvent.click(screen.getByText("Yes"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(state.submitMutate).toHaveBeenCalledTimes(1);
    expect(state.completeMutate).not.toHaveBeenCalled();

    state.headerProps?.onBack?.();
    expect(confirmSpy).toHaveBeenCalledWith(
      "You have unsaved changes. Leave anyway?",
    );
    expect(state.navigate).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it("clears unsaved-changes guard after submit succeeds", () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    state.submitMutate.mockImplementation((_payload, callbacks) => {
      callbacks?.onSuccess?.();
    });
    state.completeMutate.mockImplementation((_payload, callbacks) => {
      callbacks?.onError?.(new Error("Complete error"));
    });

    mountWorkspace();

    fireEvent.click(screen.getByText("Yes"));
    fireEvent.click(screen.getByRole("button", { name: /submit/i }));

    expect(state.submitMutate).toHaveBeenCalledTimes(1);
    expect(state.completeMutate).toHaveBeenCalledTimes(1);

    state.headerProps?.onBack?.();
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(state.navigate).toHaveBeenCalledWith(
      "/dashboard/annotations/queues/queue-1",
    );
    confirmSpy.mockRestore();
  });
});
