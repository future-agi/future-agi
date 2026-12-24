/**
 * Phase 2B-3C – Annotation workspace component tests.
 * Tests: LabelInput, AnnotateHeader, AnnotateFooter, AnnotationHistory
 */
/* eslint-disable react/prop-types */
import { beforeEach, describe, it, expect, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import LabelInput from "../annotate/label-input";
import LabelPanel from "../annotate/label-panel";
import AnnotationComparisonPanel from "../annotate/annotation-comparison-panel";
import DiscussionPanel, {
  CollaborationDrawer,
} from "../annotate/discussion-panel";
import {
  ALL_ANNOTATORS,
  WORKSPACE_MODES,
  annotationSubmitSuccessMessage,
  annotationBelongsToCurrentUser,
  canDiscussQueueItem,
  canReviewCurrentQueueItem,
  canOpenSubmissionWorkspace,
  canUseCompletedNavigation,
  getSingleAssignedOtherAnnotatorId,
  resolveAnnotationFooterProgress,
  resolveCurrentDetailNavigation,
  resolveQueueItemWorkspaceMode,
  resolveAnnotationWorkspaceMode,
  resolveSelectedAnnotatorScope,
} from "../annotate/annotation-view-mode";
import AnnotateHeader from "../annotate/annotate-header";
import AnnotateFooter from "../annotate/annotate-footer";
import AnnotationHistory from "../annotate/annotation-history";

const {
  mockCreateDiscussionComment,
  mockUpdateDiscussionComment,
  mockDeleteDiscussionComment,
  mockUseItemAnnotations,
} = vi.hoisted(() => ({
  mockCreateDiscussionComment: vi.fn(),
  mockUpdateDiscussionComment: vi.fn(),
  mockDeleteDiscussionComment: vi.fn(),
  mockUseItemAnnotations: vi.fn(() => ({ data: [] })),
}));

const {
  mockResolveDiscussionThread,
  mockReopenDiscussionThread,
  mockToggleDiscussionReaction,
  mockDiscussionMutationState,
} = vi.hoisted(() => ({
  mockResolveDiscussionThread: vi.fn(),
  mockReopenDiscussionThread: vi.fn(),
  mockToggleDiscussionReaction: vi.fn(),
  mockDiscussionMutationState: {
    create: { isPending: false, variables: undefined },
    update: { isPending: false, variables: undefined },
    delete: { isPending: false, variables: undefined },
    resolve: { isPending: false, variables: undefined },
    reopen: { isPending: false, variables: undefined },
    reaction: { isPending: false, variables: undefined },
  },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, sx, ...props }) => {
    void sx;
    return <span data-testid="iconify" data-icon={icon} {...props} />;
  },
}));

describe("resolveAnnotationWorkspaceMode", () => {
  it("allows managers and reviewers to open submission comparison on non-review queues", () => {
    expect(
      resolveAnnotationWorkspaceMode({
        requestedMode: WORKSPACE_MODES.REVIEW,
        canReview: true,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.REVIEW);
  });

  it("keeps multi-role users in annotate mode unless they explicitly request review", () => {
    expect(
      resolveAnnotationWorkspaceMode({
        requestedMode: null,
        canReview: true,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.ANNOTATE);
  });

  it("does not allow annotators to force review mode", () => {
    expect(
      resolveAnnotationWorkspaceMode({
        requestedMode: WORKSPACE_MODES.REVIEW,
        canReview: false,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.ANNOTATE);
  });

  it("defaults reviewer-only users to review mode", () => {
    expect(
      resolveAnnotationWorkspaceMode({
        requestedMode: null,
        canReview: true,
        canAnnotate: false,
      }),
    ).toBe(WORKSPACE_MODES.REVIEW);
  });

  it("blocks review actions when the pending item includes the current user's submission", () => {
    expect(
      canReviewCurrentQueueItem({
        isReviewMode: true,
        currentUserId: "user-1",
        item: { review_status: "pending_review" },
        annotations: [
          { annotator: "user-1", label_id: "label-1", value: "positive" },
          { annotator: "user-2", label_id: "label-1", value: "negative" },
        ],
      }),
    ).toBe(false);
  });

  it("allows review actions for another annotator's pending submission", () => {
    expect(
      canReviewCurrentQueueItem({
        isReviewMode: true,
        currentUserId: "reviewer-1",
        item: { review_status: "pending_review" },
        annotations: [
          { annotator: "user-2", label_id: "label-1", value: "negative" },
        ],
      }),
    ).toBe(true);
  });

  it("recognizes generated annotator_id fields as current-user submissions", () => {
    expect(
      annotationBelongsToCurrentUser(
        { annotator_id: "user-1", label_id: "label-1" },
        "user-1",
      ),
    ).toBe(true);
  });

  it("honors annotate mode for multi-role users when requested", () => {
    expect(
      resolveAnnotationWorkspaceMode({
        requestedMode: WORKSPACE_MODES.ANNOTATE,
        canReview: true,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.ANNOTATE);
  });
});

describe("queue detail workspace mode helpers", () => {
  it("only enables completed-item navigation for active annotator queues", () => {
    expect(
      canUseCompletedNavigation({
        isReviewMode: false,
        canAnnotate: true,
        queueStatus: "active",
      }),
    ).toBe(true);
    expect(
      canUseCompletedNavigation({
        isReviewMode: false,
        canAnnotate: true,
        queueStatus: "completed",
      }),
    ).toBe(false);
    expect(
      canUseCompletedNavigation({
        isReviewMode: false,
        canAnnotate: false,
        queueStatus: "active",
      }),
    ).toBe(false);
    expect(
      canUseCompletedNavigation({
        isReviewMode: true,
        canAnnotate: true,
        queueStatus: "active",
      }),
    ).toBe(false);
  });

  it("allows managers and reviewers to open submissions on active or completed queues", () => {
    expect(
      canOpenSubmissionWorkspace({
        itemCount: 1,
        canViewSubmissions: true,
        queueStatus: "active",
      }),
    ).toBe(true);
    expect(
      canOpenSubmissionWorkspace({
        itemCount: 1,
        canViewSubmissions: true,
        queueStatus: "completed",
      }),
    ).toBe(true);
  });

  it("does not open submissions without items, permission, or an open queue state", () => {
    expect(
      canOpenSubmissionWorkspace({
        itemCount: 0,
        canViewSubmissions: true,
        queueStatus: "active",
      }),
    ).toBe(false);
    expect(
      canOpenSubmissionWorkspace({
        itemCount: 1,
        canViewSubmissions: false,
        queueStatus: "active",
      }),
    ).toBe(false);
    expect(
      canOpenSubmissionWorkspace({
        itemCount: 1,
        canViewSubmissions: true,
        queueStatus: "draft",
      }),
    ).toBe(false);
  });

  it("routes completed and pending-review rows to comparison mode for reviewers", () => {
    expect(
      resolveQueueItemWorkspaceMode({
        item: { status: "completed", review_status: null },
        canViewSubmissions: true,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.REVIEW);
    expect(
      resolveQueueItemWorkspaceMode({
        item: { status: "in_progress", review_status: "pending_review" },
        canViewSubmissions: true,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.REVIEW);
  });

  it("keeps multi-role users in annotate mode for editable non-review rows", () => {
    expect(
      resolveQueueItemWorkspaceMode({
        item: { status: "pending", review_status: null },
        canViewSubmissions: true,
        canAnnotate: true,
      }),
    ).toBe(WORKSPACE_MODES.ANNOTATE);
  });

  it("routes reviewer-only users to comparison mode for any row", () => {
    expect(
      resolveQueueItemWorkspaceMode({
        item: { status: "pending", review_status: null },
        canViewSubmissions: true,
        canAnnotate: false,
      }),
    ).toBe(WORKSPACE_MODES.REVIEW);
  });

  it("lets reviewers scope annotate detail to a selected annotator outside review mode", () => {
    expect(
      resolveSelectedAnnotatorScope({
        canReview: true,
        viewingAnnotatorId: "user-2",
        currentUserId: "user-1",
      }),
    ).toEqual({
      scopedAnnotatorId: "user-2",
      isViewingOtherAnnotator: true,
    });
    expect(
      resolveSelectedAnnotatorScope({
        canReview: true,
        viewingAnnotatorId: "user-1",
        currentUserId: "user-1",
      }),
    ).toEqual({
      scopedAnnotatorId: "user-1",
      isViewingOtherAnnotator: false,
    });
  });

  it("does not scope all-annotator or unauthorized selections", () => {
    expect(
      resolveSelectedAnnotatorScope({
        canReview: true,
        viewingAnnotatorId: ALL_ANNOTATORS,
        currentUserId: "user-1",
      }),
    ).toEqual({
      scopedAnnotatorId: undefined,
      isViewingOtherAnnotator: false,
    });
    expect(
      resolveSelectedAnnotatorScope({
        canReview: false,
        viewingAnnotatorId: "user-2",
        currentUserId: "user-1",
      }),
    ).toEqual({
      scopedAnnotatorId: undefined,
      isViewingOtherAnnotator: false,
    });
  });

  it("auto-selects a single assigned annotator for manager view-only items", () => {
    expect(
      getSingleAssignedOtherAnnotatorId(
        [{ id: "user-2", name: "Narda" }],
        "user-1",
      ),
    ).toBe("user-2");
    expect(
      getSingleAssignedOtherAnnotatorId(
        [
          { id: "user-2", name: "Narda" },
          { id: "user-3", name: "Kartik" },
        ],
        "user-1",
      ),
    ).toBeNull();
    expect(
      getSingleAssignedOtherAnnotatorId(
        [{ id: "user-1", name: "Current" }],
        "user-1",
      ),
    ).toBeNull();
  });

  describe("canDiscussQueueItem", () => {
    it("blocks assigned-to-other annotators from commenting", () => {
      expect(
        canDiscussQueueItem({
          canAnnotate: true,
          canReview: false,
          isBlockedAssignedToOther: true,
        }),
      ).toBe(false);
    });

    it("allows reviewers and assigned annotators to comment", () => {
      expect(
        canDiscussQueueItem({
          canAnnotate: false,
          canReview: true,
          isBlockedAssignedToOther: false,
        }),
      ).toBe(true);
      expect(
        canDiscussQueueItem({
          canAnnotate: true,
          canReview: false,
          isBlockedAssignedToOther: false,
        }),
      ).toBe(true);
    });
  });

  describe("resolveAnnotationFooterProgress", () => {
    it("uses assigned-slice progress for annotator navigation", () => {
      expect(
        resolveAnnotationFooterProgress({
          isReviewMode: false,
          progress: {
            total: 7,
            current_position: 5,
            user_progress: { total: 4, current_position: 2 },
          },
        }),
      ).toEqual({ currentPosition: 2, total: 4 });
    });

    it("uses queue-wide progress in review navigation", () => {
      expect(
        resolveAnnotationFooterProgress({
          isReviewMode: true,
          progress: {
            total: 7,
            current_position: 5,
            user_progress: { total: 4, current_position: 2 },
          },
        }),
      ).toEqual({ currentPosition: 5, total: 7 });
    });

    it("falls back to queue-wide progress when user_progress is 1/1 while navigating across more queue items", () => {
      expect(
        resolveAnnotationFooterProgress({
          isReviewMode: false,
          hasPrev: false,
          hasNext: true,
          progress: {
            total: 5,
            current_position: 2,
            user_progress: { total: 1, current_position: 1 },
          },
        }),
      ).toEqual({ currentPosition: 2, total: 5 });
    });

    it("falls back to queue-wide progress when user_progress current_position is null", () => {
      expect(
        resolveAnnotationFooterProgress({
          isReviewMode: false,
          hasPrev: true,
          hasNext: false,
          progress: {
            total: 6,
            current_position: 4,
            user_progress: { total: 1, current_position: null },
          },
        }),
      ).toEqual({ currentPosition: 4, total: 6 });
    });
  });

  describe("annotationSubmitSuccessMessage", () => {
    it("confirms when a review submission advances to the next item", () => {
      expect(
        annotationSubmitSuccessMessage({
          requiresReview: true,
          hasNextItem: true,
        }),
      ).toBe("Submitted for review. Moved to next item.");
    });

    it("uses save copy for queues without review", () => {
      expect(
        annotationSubmitSuccessMessage({
          requiresReview: false,
          hasNextItem: false,
        }),
      ).toBe("Saved. No more items in this queue.");
    });
  });

  describe("resolveCurrentDetailNavigation", () => {
    it("uses adjacent item ids only when detail matches the current navigation scope", () => {
      expect(
        resolveCurrentDetailNavigation({
          detail: {
            item: { id: "item-1" },
            next_item_id: "item-2",
            prev_item_id: "item-0",
          },
          currentItemId: "item-1",
          detailFetching: false,
          loadedScopeKey: "include-completed",
          currentScopeKey: "include-completed",
        }),
      ).toEqual({
        isCurrent: true,
        nextItemId: "item-2",
        prevItemId: "item-0",
      });
    });

    it("ignores stale adjacent ids after completed visibility changes", () => {
      expect(
        resolveCurrentDetailNavigation({
          detail: {
            item: { id: "item-1" },
            next_item_id: "completed-item",
            prev_item_id: "previous-item",
          },
          currentItemId: "item-1",
          detailFetching: true,
          loadedScopeKey: "include-completed",
          currentScopeKey: "open-only",
        }),
      ).toEqual({ isCurrent: false, nextItemId: null, prevItemId: null });
    });

    it("ignores adjacent ids from a different detail item", () => {
      expect(
        resolveCurrentDetailNavigation({
          detail: {
            item: { id: "item-2" },
            next_item_id: "item-3",
            prev_item_id: "item-1",
          },
          currentItemId: "item-1",
          detailFetching: false,
          loadedScopeKey: "open-only",
          currentScopeKey: "open-only",
        }),
      ).toEqual({ isCurrent: false, nextItemId: null, prevItemId: null });
    });
  });
});

vi.mock("src/utils/format-time", () => ({
  fDateTime: () => "Jan 1, 2025 12:00",
  fToNowStrict: () => "5 minutes ago",
}));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => <div>{text}</div>,
}));

// Mock API hook for annotation history
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useItemAnnotations: mockUseItemAnnotations,
  useCreateDiscussionComment: vi.fn(() => ({
    mutate: mockCreateDiscussionComment,
    ...mockDiscussionMutationState.create,
  })),
  useUpdateDiscussionComment: vi.fn(() => ({
    mutate: mockUpdateDiscussionComment,
    ...mockDiscussionMutationState.update,
  })),
  useDeleteDiscussionComment: vi.fn(() => ({
    mutate: mockDeleteDiscussionComment,
    ...mockDiscussionMutationState.delete,
  })),
  useResolveDiscussionThread: vi.fn(() => ({
    mutate: mockResolveDiscussionThread,
    ...mockDiscussionMutationState.resolve,
  })),
  useReopenDiscussionThread: vi.fn(() => ({
    mutate: mockReopenDiscussionThread,
    ...mockDiscussionMutationState.reopen,
  })),
  useToggleDiscussionReaction: vi.fn(() => ({
    mutate: mockToggleDiscussionReaction,
    ...mockDiscussionMutationState.reaction,
  })),
}));

beforeEach(() => {
  mockCreateDiscussionComment.mockClear();
  mockUseItemAnnotations.mockReset();
  mockUseItemAnnotations.mockReturnValue({ data: [] });
  mockUpdateDiscussionComment.mockClear();
  mockDeleteDiscussionComment.mockClear();
  mockResolveDiscussionThread.mockClear();
  mockReopenDiscussionThread.mockClear();
  mockToggleDiscussionReaction.mockClear();
  mockDiscussionMutationState.create = {
    isPending: false,
    variables: undefined,
  };
  mockDiscussionMutationState.update = {
    isPending: false,
    variables: undefined,
  };
  mockDiscussionMutationState.delete = {
    isPending: false,
    variables: undefined,
  };
  mockDiscussionMutationState.resolve = {
    isPending: false,
    variables: undefined,
  };
  mockDiscussionMutationState.reopen = {
    isPending: false,
    variables: undefined,
  };
  mockDiscussionMutationState.reaction = {
    isPending: false,
    variables: undefined,
  };
});

// ---------------------------------------------------------------------------
// LabelInput
// ---------------------------------------------------------------------------
describe("LabelInput", () => {
  it("renders label name", () => {
    render(
      <LabelInput
        label={{ name: "Quality", type: "star", settings: { no_of_stars: 5 } }}
        value={{}}
        onChange={() => {}}
      />,
    );
    expect(screen.getByText("Quality")).toBeInTheDocument();
  });

  it("shows required indicator", () => {
    render(
      <LabelInput
        label={{ name: "Test", type: "text", settings: {}, required: true }}
        value={{}}
        onChange={() => {}}
      />,
    );
    expect(screen.getByText("*")).toBeInTheDocument();
  });

  it("shows description when provided", () => {
    render(
      <LabelInput
        label={{
          name: "Test",
          type: "text",
          settings: {},
          description: "Help text",
        }}
        value={{}}
        onChange={() => {}}
      />,
    );
    expect(screen.getByText("Help text")).toBeInTheDocument();
  });

  describe("star type", () => {
    it("renders star icons for each star", () => {
      render(
        <LabelInput
          label={{ name: "Stars", type: "star", settings: { no_of_stars: 5 } }}
          value={{ rating: 3 }}
          onChange={() => {}}
        />,
      );
      // Custom StarInput renders Iconify star icons
      const starIcons = screen
        .getAllByTestId("iconify")
        .filter(
          (el) =>
            el.getAttribute("data-icon") === "solar:star-bold" ||
            el.getAttribute("data-icon") === "solar:star-line-duotone",
        );
      expect(starIcons).toHaveLength(5);
    });
  });

  describe("categorical type (single)", () => {
    it("renders radio options", () => {
      render(
        <LabelInput
          label={{
            name: "Cat",
            type: "categorical",
            settings: { options: ["Good", "Bad"], multi_choice: false },
          }}
          value={{ selected: [] }}
          onChange={() => {}}
        />,
      );
      expect(screen.getByText("Good")).toBeInTheDocument();
      expect(screen.getByText("Bad")).toBeInTheDocument();
    });
  });

  describe("numeric type", () => {
    it("renders slider and text input", () => {
      render(
        <LabelInput
          label={{
            name: "Score",
            type: "numeric",
            settings: { min: 0, max: 10, step: 1 },
          }}
          value={{ value: 5 }}
          onChange={() => {}}
        />,
      );
      // MUI Slider has role slider
      expect(screen.getByRole("slider")).toBeInTheDocument();
      expect(screen.getByRole("spinbutton")).toBeInTheDocument();
    });

    it("renders discrete buttons when display_type is button", async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      render(
        <LabelInput
          label={{
            name: "Score",
            type: "numeric",
            settings: {
              min: 0,
              max: 4,
              step_size: 2,
              display_type: "button",
            },
          }}
          value={{ value: 2 }}
          onChange={onChange}
        />,
      );

      expect(screen.queryByRole("slider")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "0" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "2" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "4" })).toBeInTheDocument();
      expect(screen.getByRole("spinbutton")).toHaveAttribute("step", "2");

      await user.click(screen.getByRole("button", { name: "4" }));
      expect(onChange).toHaveBeenCalledWith({ value: 4 });
    });
  });

  describe("text type", () => {
    it("renders textarea", () => {
      render(
        <LabelInput
          label={{
            name: "Comment",
            type: "text",
            settings: { placeholder: "Write here...", max_length: 500 },
          }}
          value={{ text: "" }}
          onChange={() => {}}
        />,
      );
      expect(screen.getByPlaceholderText("Write here...")).toBeInTheDocument();
    });

    it("calls onChange on text input (debounced)", async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      render(
        <LabelInput
          label={{
            name: "Comment",
            type: "text",
            settings: { placeholder: "Enter text..." },
          }}
          value={{ text: "" }}
          onChange={onChange}
        />,
      );
      await user.type(screen.getByPlaceholderText("Enter text..."), "A");
      // DebouncedTextInput fires onChange after 300ms debounce
      await waitFor(
        () => {
          expect(onChange).toHaveBeenCalledWith({ text: "A" });
        },
        { timeout: 1000 },
      );
    });
  });

  describe("thumbs_up_down type", () => {
    it("renders Yes and No labels", () => {
      render(
        <LabelInput
          label={{ name: "Vote", type: "thumbs_up_down", settings: {} }}
          value={{}}
          onChange={() => {}}
        />,
      );
      expect(screen.getByText("Yes")).toBeInTheDocument();
      expect(screen.getByText("No")).toBeInTheDocument();
    });

    it("calls onChange with 'up' when Yes clicked", async () => {
      const user = userEvent.setup();
      const onChange = vi.fn();
      render(
        <LabelInput
          label={{ name: "Vote", type: "thumbs_up_down", settings: {} }}
          value={{}}
          onChange={onChange}
        />,
      );
      await user.click(screen.getByText("Yes"));
      expect(onChange).toHaveBeenCalledWith({ value: "up" });
    });
  });
});

// ---------------------------------------------------------------------------
// LabelPanel
// ---------------------------------------------------------------------------
describe("LabelPanel", () => {
  it("submits separate notes for each note-enabled label", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();

    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: true,
          },
          {
            id: "ql-2",
            label_id: "label-2",
            name: "Latency",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: true,
          },
        ]}
        annotations={[]}
        onSubmit={onSubmit}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    await user.click(screen.getAllByText("Yes")[0]);
    await user.click(screen.getAllByText("No")[1]);
    const noteFields = screen.getAllByPlaceholderText(
      "Add notes for this label...",
    );
    await user.type(noteFields[0], "content note");
    await user.type(noteFields[1], "latency note");
    await user.click(screen.getByRole("button", { name: /submit & next/i }));

    expect(onSubmit).toHaveBeenCalledWith({
      annotations: [
        {
          label_id: "label-1",
          value: { value: "up" },
          notes: "content note",
        },
        {
          label_id: "label-2",
          value: { value: "down" },
          notes: "latency note",
        },
      ],
      itemNotes: "",
    });
  });

  it("keeps the submit action sticky and fully reachable", async () => {
    const user = userEvent.setup();

    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: false,
          },
        ]}
        annotations={[]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
        submitLabel="Submit for Review"
      />,
    );

    await user.click(screen.getByText("Yes"));

    const action = screen.getByTestId("annotation-submit-action");
    expect(action).toHaveAttribute("data-sticky-action", "true");
    expect(action).toContainElement(
      screen.getByRole("button", { name: /submit for review/i }),
    );
  });

  it("enables submit only when every label is answered and re-disables on clear", async () => {
    const user = userEvent.setup();

    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: false,
          },
          {
            id: "ql-2",
            label_id: "label-2",
            name: "Latency",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: false,
          },
        ]}
        annotations={[]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
        submitLabel="Submit for Review"
      />,
    );

    const submit = () =>
      screen.getByRole("button", { name: /submit for review/i });

    expect(submit()).toBeDisabled();

    // One of two labels answered → still disabled.
    await user.click(screen.getAllByText("Yes")[0]);
    expect(submit()).toBeDisabled();

    // Both answered → enabled.
    await user.click(screen.getAllByText("No")[1]);
    expect(submit()).toBeEnabled();

    // Clearing the first label re-disables it.
    await user.click(screen.getAllByText("Yes")[0]);
    expect(submit()).toBeDisabled();
  });

  it("prefills and submits whole-item notes", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();

    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: false,
          },
        ]}
        annotations={[]}
        initialItemNotes="existing whole item note"
        onSubmit={onSubmit}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    const itemNotes = screen.getByPlaceholderText("Add notes for this item...");
    expect(itemNotes).toHaveValue("existing whole item note");

    await user.clear(itemNotes);
    await user.type(itemNotes, "updated whole item note");
    await user.click(screen.getByText("Yes"));
    await user.click(screen.getByRole("button", { name: /submit & next/i }));

    expect(onSubmit).toHaveBeenCalledWith({
      annotations: [
        {
          label_id: "label-1",
          value: { value: "up" },
        },
      ],
      itemNotes: "updated whole item note",
    });
  });

  it("does not carry stale annotation values when moving to another item", async () => {
    const onSubmit = vi.fn();
    const label = {
      id: "ql-1",
      label_id: "label-1",
      name: "Content",
      type: "thumbs_up_down",
      settings: {},
      allow_notes: true,
    };
    const previousItemAnnotations = [
      {
        label_id: "label-1",
        value: { value: "up" },
        notes: "old label note",
      },
    ];

    const { rerender } = render(
      <LabelPanel
        labels={[label]}
        annotations={previousItemAnnotations}
        initialItemNotes="old item note"
        onSubmit={onSubmit}
        queueId="queue-1"
        itemId="item-1"
        detailItemId="item-1"
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByPlaceholderText("Add notes for this label..."),
      ).toHaveValue("old label note");
    });

    rerender(
      <LabelPanel
        labels={[label]}
        annotations={[...previousItemAnnotations]}
        initialItemNotes="old item note"
        onSubmit={onSubmit}
        queueId="queue-1"
        itemId="item-2"
        detailItemId="item-1"
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByPlaceholderText("Add notes for this label..."),
      ).toHaveValue("");
    });
    expect(
      screen.getByPlaceholderText("Add notes for this item..."),
    ).toHaveValue("");

    expect(
      screen.getByRole("button", { name: /submit & next/i }),
    ).toBeDisabled();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("can label the submit action as submit for review", async () => {
    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: false,
          },
        ]}
        annotations={[
          {
            label_id: "label-1",
            value: { value: "up" },
          },
        ]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
        submitLabel="Submit for Review"
      />,
    );

    expect(
      screen.getByRole("button", { name: /submit for review/i }),
    ).toBeInTheDocument();
  });

  it("shows read-only reason and hides submit action", () => {
    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: false,
          },
        ]}
        annotations={[
          {
            label_id: "label-1",
            value: { value: "up" },
          },
        ]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
        readOnly
        readOnlyReason="This item is waiting for review."
      />,
    );

    expect(
      screen.getByText("This item is waiting for review."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /submit/i }),
    ).not.toBeInTheDocument();
  });

  it("does not use whole-item notes as label notes", async () => {
    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Content",
            type: "thumbs_up_down",
            settings: {},
            allow_notes: true,
          },
        ]}
        annotations={[
          {
            label_id: "label-1",
            value: { value: "up" },
          },
        ]}
        initialItemNotes="trace-level-only note"
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByPlaceholderText("Add notes for this item..."),
      ).toHaveValue("trace-level-only note");
      expect(
        screen.getByPlaceholderText("Add notes for this label..."),
      ).toHaveValue("");
    });
  });

  it("shows reviewer feedback on returned items", () => {
    render(
      <LabelPanel
        labels={[]}
        annotations={[]}
        reviewFeedback="Please re-check the sentiment label."
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByText("Reviewer feedback")).toBeInTheDocument();
    expect(
      screen.getByText("Please re-check the sentiment label."),
    ).toBeInTheDocument();
  });

  it("shows label-specific reviewer feedback on returned items", () => {
    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Sentiment",
            type: "categorical",
            settings: {},
          },
        ]}
        annotations={[]}
        reviewComments={[
          {
            id: "comment-1",
            comment: "Please re-check the whole item.",
            reviewer_name: "Reviewer One",
          },
          {
            id: "comment-2",
            label_id: "label-1",
            label_name: "Sentiment",
            comment: "This label should be negative.",
            reviewer_name: "Reviewer One",
          },
        ]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(
      screen.getByText("Please re-check the whole item."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("This label should be negative."),
    ).toBeInTheDocument();
    expect(screen.getAllByText("Reviewer One").length).toBeGreaterThan(0);
  });

  it("shows feedback time and highlights the focused comment scope", () => {
    const { container } = render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Sentiment",
            type: "text",
            settings: {},
          },
        ]}
        annotations={[]}
        reviewComments={[
          {
            id: "comment-1",
            label_id: "label-1",
            label_name: "Sentiment",
            comment: "This label needs a second pass.",
            reviewer_name: "Reviewer One",
            created_at: "2025-01-01T12:00:00Z",
          },
        ]}
        focusedCommentScope="label:label-1"
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByText("5 minutes ago")).toBeInTheDocument();
    expect(
      container.querySelector('[data-review-label-id="label-1"]'),
    ).toHaveAttribute("data-comment-focus", "true");
  });

  it("only shows targeted reviewer feedback for the current annotator", () => {
    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "Sentiment",
            type: "categorical",
            settings: {},
          },
        ]}
        annotations={[]}
        reviewComments={[
          {
            id: "comment-1",
            label_id: "label-1",
            target_annotator_id: "user-1",
            comment: "Fix your sentiment value.",
            reviewer_name: "Reviewer One",
          },
          {
            id: "comment-2",
            label_id: "label-1",
            target_annotator_id: "user-2",
            comment: "Feedback for someone else.",
            reviewer_name: "Reviewer One",
          },
        ]}
        currentUserId="user-1"
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByText("Fix your sentiment value.")).toBeInTheDocument();
    expect(
      screen.queryByText("Feedback for someone else."),
    ).not.toBeInTheDocument();
  });

  it("hides targeted reviewer feedback until the current annotator is known", () => {
    render(
      <LabelPanel
        labels={[]}
        annotations={[]}
        reviewComments={[
          {
            id: "comment-1",
            action: "request_changes",
            blocking: true,
            thread_status: "open",
            target_annotator_id: "user-1",
            comment: "Private targeted feedback.",
            reviewer_name: "Reviewer One",
          },
        ]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(
      screen.queryByText("Private targeted feedback."),
    ).not.toBeInTheDocument();
  });

  it("clears stale label notes when the selected annotator changes", async () => {
    const label = {
      id: "ql-1",
      label_id: "label-1",
      name: "Content",
      type: "thumbs_up_down",
      settings: {},
      allow_notes: true,
    };
    const annotations = [
      {
        label_id: "label-1",
        value: { value: "up" },
        notes: "previous annotator note",
      },
    ];

    const { rerender } = render(
      <LabelPanel
        labels={[label]}
        annotations={annotations}
        onSubmit={() => {}}
        queueId="queue-1"
        itemId="item-1"
        viewingAnnotatorId="user-1"
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByPlaceholderText("Add notes for this label..."),
      ).toHaveValue("previous annotator note");
    });

    rerender(
      <LabelPanel
        labels={[label]}
        annotations={annotations}
        onSubmit={() => {}}
        queueId="queue-1"
        itemId="item-1"
        viewingAnnotatorId="user-2"
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByPlaceholderText("Add notes for this label..."),
      ).toHaveValue("");
    });
  });

  it("shows selected annotator context and emits annotator changes", async () => {
    const user = userEvent.setup();
    const onViewingAnnotatorChange = vi.fn();

    render(
      <LabelPanel
        labels={[]}
        annotations={[]}
        onSubmit={() => {}}
        queueId="queue-1"
        itemId="item-1"
        annotators={[
          { user_id: "user-1", name: "Kartik" },
          { user_id: "user-2", name: "Narda" },
        ]}
        currentUserId="user-1"
        viewingAnnotatorId="user-2"
        onViewingAnnotatorChange={onViewingAnnotatorChange}
      />,
    );

    expect(
      screen.getByText("You are viewing annotations of Narda"),
    ).toBeInTheDocument();

    await user.click(screen.getByLabelText("Viewing annotator"));
    await user.click(screen.getByRole("option", { name: "Kartik (you)" }));

    expect(onViewingAnnotatorChange).toHaveBeenCalledWith("user-1");
  });

  it("does not render the old bottom discussion panel in the label form", () => {
    render(
      <LabelPanel
        labels={[]}
        annotations={[]}
        reviewComments={[
          {
            id: "comment-1",
            action: "comment",
            comment: "This is a side discussion.",
            reviewer_name: "Reviewer One",
          },
          {
            id: "comment-2",
            action: "request_changes",
            comment: "This blocks approval.",
            reviewer_name: "Reviewer One",
          },
        ]}
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(
      screen.queryByText("This is a side discussion."),
    ).not.toBeInTheDocument();
    expect(screen.getByText("This blocks approval.")).toBeInTheDocument();
    expect(screen.queryByText("Discussion")).not.toBeInTheDocument();
  });

  it("summarizes open reviewer feedback before the label form", () => {
    render(
      <LabelPanel
        labels={[]}
        annotations={[]}
        reviewComments={[
          {
            id: "feedback-1",
            action: "request_changes",
            blocking: true,
            thread_status: "open",
            comment: "@[Narda](user:user-2) needs another pass.",
            reviewer_name: "Reviewer One",
            label_name: "sentiment",
            target_annotator_id: "user-1",
          },
        ]}
        currentUserId="user-1"
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByText("Feedback to address")).toBeInTheDocument();
    expect(screen.getByText("@Narda needs another pass.")).toBeInTheDocument();
    expect(screen.getByText("sentiment")).toBeInTheDocument();
  });

  it("keeps long feedback targets available without relying on overflowing text", () => {
    const target =
      "newlabelwith notes1 / khushal.sonawat+annotation-heavy-reviewer@futureagi.local";

    render(
      <LabelPanel
        labels={[]}
        annotations={[]}
        reviewComments={[
          {
            id: "feedback-long-target",
            action: "request_changes",
            blocking: true,
            thread_status: "open",
            comment:
              "A very long reviewer note should still wrap inside the card.",
            reviewer_name: "Kartik",
            label_name: "newlabelwith notes1",
            target_annotator_name:
              "khushal.sonawat+annotation-heavy-reviewer@futureagi.local",
            target_annotator_id: "user-1",
            created_at: new Date().toISOString(),
          },
        ]}
        currentUserId="user-1"
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByTitle(target)).toBeInTheDocument();
    expect(screen.getByTestId("feedback-to-address-panel")).toHaveStyle({
      flexShrink: "0",
      overflowX: "hidden",
    });
    expect(screen.getByText("Kartik")).toBeInTheDocument();
    expect(
      screen.getByText(
        "A very long reviewer note should still wrap inside the card.",
      ),
    ).toBeInTheDocument();
  });

  it("treats legacy threadless request-change feedback as actionable", () => {
    render(
      <LabelPanel
        labels={[
          {
            id: "ql-1",
            label_id: "label-1",
            name: "sentiment",
            type: "text",
            settings: {},
          },
        ]}
        annotations={[]}
        reviewComments={[
          {
            id: "legacy-feedback-1",
            action: "request_changes",
            blocking: true,
            thread_status: null,
            label_id: "label-1",
            label_name: "sentiment",
            comment: "Legacy feedback still needs work.",
            reviewer_name: "Reviewer One",
            target_annotator_id: "user-1",
          },
        ]}
        currentUserId="user-1"
        onSubmit={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByText("Feedback to address")).toBeInTheDocument();
    expect(
      screen.getAllByText("Legacy feedback still needs work.").length,
    ).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// AnnotationComparisonPanel
// ---------------------------------------------------------------------------
describe("AnnotationComparisonPanel", () => {
  const labels = [
    {
      id: "ql-1",
      label_id: "label-1",
      name: "thumbs",
      type: "thumbs_up_down",
      settings: {},
    },
    {
      id: "ql-2",
      label_id: "label-2",
      name: "cat",
      type: "categorical",
      settings: { multi_choice: true, options: ["1", "2"] },
    },
  ];

  const annotators = [
    {
      user_id: "user-1",
      name: "Kartik",
      email: "kartik.nvj@futureagi.com",
    },
    {
      user_id: "user-2",
      name: "Narda",
      email: "narda@example.com",
    },
  ];
  const reviewAnnotations = [
    {
      id: "ann-review-1",
      annotator: "user-2",
      annotator_name: "Narda",
      annotator_email: "narda@example.com",
      label_id: "label-1",
      label_type: "thumbs_up_down",
      value: { value: "down" },
    },
    {
      id: "ann-review-2",
      annotator: "user-1",
      annotator_name: "Kartik",
      annotator_email: "kartik.nvj@futureagi.com",
      label_id: "label-2",
      label_type: "categorical",
      value: ["1"],
    },
  ];

  it("shows all annotators side by side with disagreement and notes", () => {
    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        annotations={[
          {
            id: "ann-1",
            annotator: "user-1",
            annotator_name: "Kartik",
            annotator_email: "kartik.nvj@futureagi.com",
            label_id: "label-1",
            label_type: "thumbs_up_down",
            value: { value: "up" },
            notes: "kartik note",
          },
          {
            id: "ann-2",
            annotator: "user-2",
            annotator_name: "Narda",
            annotator_email: "narda@example.com",
            label_id: "label-1",
            label_type: "thumbs_up_down",
            value: { value: "down" },
            notes: "narda note",
          },
        ]}
        spanNotes={[
          {
            id: "note-1",
            annotator: "narda@example.com",
            notes: "whole item note",
          },
        ]}
      />,
    );

    expect(screen.getByText("All annotators")).toBeInTheDocument();
    expect(screen.getByText("Score matrix")).toBeInTheDocument();
    expect(screen.getAllByText("Kartik (you)").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Narda").length).toBeGreaterThan(0);
    expect(screen.getByText("Disagreement")).toBeInTheDocument();
    expect(screen.getByText(/kartik note/)).toBeInTheDocument();
    expect(screen.getByText(/narda note/)).toBeInTheDocument();
    expect(screen.getByText("whole item note")).toBeInTheDocument();
  });

  it("filters comparison rows and item notes when one annotator is selected", () => {
    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        currentUserId="user-1"
        viewingAnnotatorId="user-2"
        queueId="queue-1"
        itemId="item-1"
        annotations={[
          {
            id: "ann-1",
            annotator: "user-1",
            annotator_name: "Kartik",
            annotator_email: "kartik.nvj@futureagi.com",
            label_id: "label-1",
            label_type: "thumbs_up_down",
            value: { value: "up" },
            notes: "kartik note",
          },
          {
            id: "ann-2",
            annotator: "user-2",
            annotator_name: "Narda",
            annotator_email: "narda@example.com",
            label_id: "label-1",
            label_type: "thumbs_up_down",
            value: { value: "down" },
            notes: "narda note",
          },
        ]}
        spanNotes={[
          {
            id: "note-1",
            annotator_id: "user-1",
            annotator: "kartik.nvj@futureagi.com",
            notes: "kartik whole item note",
          },
          {
            id: "note-2",
            annotator_id: "user-2",
            annotator: "narda@example.com",
            notes: "narda whole item note",
          },
        ]}
      />,
    );

    expect(screen.getByText(/Showing only Narda/)).toBeInTheDocument();
    expect(screen.getByText("Answer review")).toBeInTheDocument();
    expect(screen.queryByText("Score matrix")).not.toBeInTheDocument();
    expect(screen.getAllByText("Narda").length).toBeGreaterThan(0);
    expect(screen.queryByText("Disagreement")).not.toBeInTheDocument();
    expect(screen.queryByText(/kartik note/)).not.toBeInTheDocument();
    expect(screen.getByText(/narda note/)).toBeInTheDocument();
    expect(
      screen.queryByText("kartik whole item note"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("narda whole item note")).toBeInTheDocument();
  });

  it("emits single annotator selection from the comparison switcher", async () => {
    const user = userEvent.setup();
    const onViewingAnnotatorChange = vi.fn();

    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        onViewingAnnotatorChange={onViewingAnnotatorChange}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    await user.click(
      within(
        screen.getByRole("group", { name: "Viewing annotator" }),
      ).getByRole("button", { name: "Narda" }),
    );

    expect(onViewingAnnotatorChange).toHaveBeenCalledWith("user-2");
  });

  it("keeps the score matrix usable when many annotators are present", () => {
    const manyAnnotators = Array.from({ length: 7 }, (_, index) => ({
      user_id: `user-${index + 1}`,
      name: `Reviewer ${index + 1}`,
      email: `reviewer-${index + 1}@example.com`,
    }));

    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={manyAnnotators}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
      />,
    );

    expect(screen.getByText("Score matrix")).toBeInTheDocument();
    expect(screen.getByText("7 annotators")).toBeInTheDocument();
    expect(screen.getByText("Scroll")).toBeInTheDocument();
    expect(screen.getAllByText("Reviewer 7").length).toBeGreaterThan(0);
  });

  it("lets reviewer discussions mention non-annotator queue members", async () => {
    const user = userEvent.setup();
    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={[
          ...annotators.slice(0, 1),
          {
            user_id: "reviewer-1",
            name: "QA Reviewer",
            email: "qa-reviewer@example.com",
            roles: ["reviewer"],
          },
        ]}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        canTargetMembers
      />,
    );

    await user.type(screen.getByLabelText("Comment"), "@qa");

    expect(await screen.findByText("@QA Reviewer")).toBeInTheDocument();
  });

  it("blocks comment actions for users who are not queue members", () => {
    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators.slice(0, 1)}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        canComment={false}
        threads={[
          {
            id: "thread-1",
            action: "comment",
            status: "open",
            comments: [
              {
                id: "comment-1",
                action: "comment",
                comment: "Visible context only.",
                reviewer_name: "Reviewer One",
              },
            ],
          },
        ]}
      />,
    );

    expect(
      screen.getByText("Only queue members can comment on this item."),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Comment")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reply" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Resolve thread" }),
    ).toBeDisabled();
  });

  it("creates a drawer comment from typed label and person tags", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        item={{ id: "item-1", source_type: "trace" }}
        labels={labels}
        members={[
          ...annotators.slice(0, 1),
          {
            user_id: "reviewer-1",
            name: "QA Reviewer",
            email: "qa-reviewer@example.com",
            roles: ["reviewer"],
          },
        ]}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        canTargetMembers
      />,
    );

    expect(
      screen.queryByRole("button", { name: "#thumbs" }),
    ).not.toBeInTheDocument();
    await user.type(
      screen.getByLabelText("Comment"),
      "#thumbs @QA Reviewer please check this",
    );
    await user.click(screen.getByRole("button", { name: "Send" }));

    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      expect.objectContaining({
        queueId: "queue-1",
        itemId: "item-1",
        labelId: "label-1",
        targetAnnotatorId: "reviewer-1",
        mentionedUserIds: ["reviewer-1"],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
    expect(mockCreateDiscussionComment.mock.calls[0][0].comment).toContain(
      "@QA Reviewer",
    );
  });

  it("does not swallow Enter when typed drawer tags have no suggestion", async () => {
    const user = userEvent.setup();

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        canTargetMembers
      />,
    );

    const commentField = screen.getByLabelText("Comment");
    await user.type(commentField, "#missing{Enter}next");
    expect(commentField).toHaveValue("#missing\nnext");

    await user.clear(commentField);
    await user.type(commentField, "@ghost{Enter}next");
    expect(commentField).toHaveValue("@ghost\nnext");
  });

  it("keeps threadless comments when their id matches a real thread id", () => {
    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        threads={[
          {
            id: "comment-1",
            action: "comment",
            status: "open",
            comments: [
              {
                id: "nested-comment-1",
                action: "comment",
                comment: "Real thread context.",
                reviewer_name: "Reviewer One",
              },
            ],
          },
        ]}
        comments={[
          {
            id: "comment-1",
            action: "comment",
            comment: "Legacy threadless context.",
            reviewer_name: "Reviewer Two",
          },
        ]}
      />,
    );

    expect(screen.getByText("Real thread context.")).toBeInTheDocument();
    expect(screen.getByText("Legacy threadless context.")).toBeInTheDocument();
  });

  it("closes the persistent comments drawer with Escape", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    render(
      <CollaborationDrawer
        open
        onClose={onClose}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
      />,
    );

    await user.keyboard("{Escape}");

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("dismisses inline suggestions before Escape closes the comments drawer", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    render(
      <CollaborationDrawer
        open
        onClose={onClose}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
      />,
    );

    await user.type(screen.getByLabelText("Comment"), "@");
    expect(
      await screen.findByRole("listbox", { name: "Mention suggestions" }),
    ).toBeInTheDocument();

    await user.keyboard("{Escape}");

    expect(
      screen.queryByRole("listbox", { name: "Mention suggestions" }),
    ).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("supports replying, resolving, reopening, and reacting in drawer threads", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();
    mockResolveDiscussionThread.mockClear();
    mockReopenDiscussionThread.mockClear();
    mockToggleDiscussionReaction.mockClear();
    const onFocusScope = vi.fn();

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators.slice(0, 1)}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        threads={[
          {
            id: "thread-1",
            action: "comment",
            status: "open",
            created_at: "2025-01-01T12:00:00Z",
            label_id: "label-1",
            label_name: "thumbs",
            comments: [
              {
                id: "comment-1",
                action: "comment",
                comment: "Please review #thumbs score.",
                reviewer_name: "Reviewer One",
                created_at: "2025-01-01T12:01:00Z",
                reactions: [{ emoji: "👍", count: 1 }],
              },
            ],
          },
          {
            id: "thread-2",
            action: "comment",
            status: "resolved",
            created_at: "2025-01-01T12:00:00Z",
            resolved_at: "2025-01-01T12:05:00Z",
            comments: [
              {
                id: "comment-2",
                action: "comment",
                comment: "Resolved context.",
                reviewer_name: "Reviewer One",
                created_at: "2025-01-01T12:02:00Z",
              },
            ],
          },
        ]}
        onFocusScope={onFocusScope}
      />,
    );

    expect(screen.getByText("1 active")).toBeInTheDocument();
    expect(screen.getAllByText("Resolved").length).toBeGreaterThan(0);
    expect(screen.getAllByText(/5 minutes ago/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Created 5 minutes ago/).length).toBeGreaterThan(
      0,
    );
    expect(screen.getByText(/Resolved 5 minutes ago/)).toBeInTheDocument();
    expect(screen.getByText("Open threads")).toBeInTheDocument();
    expect(screen.getByText("Resolved threads")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "#thumbs" }));
    expect(onFocusScope).toHaveBeenCalledWith({
      labelId: "label-1",
      targetAnnotatorId: "",
    });
    await user.click(screen.getByRole("button", { name: "Focus #thumbs" }));
    expect(onFocusScope).toHaveBeenLastCalledWith({
      labelId: "label-1",
      targetAnnotatorId: "",
    });

    await user.click(screen.getByRole("button", { name: "Reply" }));
    await user.type(screen.getAllByLabelText("Comment").at(-1), "done");
    await user.click(screen.getAllByRole("button", { name: "Reply" }).at(-1));
    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      expect.objectContaining({ threadId: "thread-1", comment: "done" }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );

    await user.click(screen.getByRole("button", { name: "Resolve thread" }));
    expect(mockResolveDiscussionThread).toHaveBeenCalledWith({
      queueId: "queue-1",
      itemId: "item-1",
      threadId: "thread-1",
    });

    await user.click(screen.getByRole("button", { name: "Reopen thread" }));
    expect(mockReopenDiscussionThread).toHaveBeenCalledWith({
      queueId: "queue-1",
      itemId: "item-1",
      threadId: "thread-2",
    });

    await user.click(
      screen.getAllByRole("button", { name: "Add reaction" })[0],
    );
    await user.click(
      await screen.findByRole("button", { name: "React with 🚀 Ship it" }),
    );
    expect(mockToggleDiscussionReaction).toHaveBeenCalledWith({
      queueId: "queue-1",
      itemId: "item-1",
      commentId: "comment-1",
      emoji: "🚀",
    });
  });

  it("keeps resolved threads read-only until reopened", async () => {
    const user = userEvent.setup();
    mockReopenDiscussionThread.mockClear();

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        threads={[
          {
            id: "thread-open",
            action: "comment",
            status: "open",
            comments: [
              {
                id: "comment-open",
                action: "comment",
                comment: "Active context.",
                reviewer_name: "Reviewer One",
              },
            ],
          },
          {
            id: "thread-resolved",
            action: "comment",
            status: "resolved",
            comments: [
              {
                id: "comment-resolved",
                action: "comment",
                comment: "Resolved context.",
                reviewer_name: "Reviewer One",
              },
            ],
          },
        ]}
      />,
    );

    expect(screen.getByText("Open threads")).toBeInTheDocument();
    expect(screen.getByText("Resolved threads")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Reply" })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Reopen thread" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Reopen thread" }));
    expect(mockReopenDiscussionThread).toHaveBeenCalledWith({
      queueId: "queue-1",
      itemId: "item-1",
      threadId: "thread-resolved",
    });
  });

  it("shows resolve and reopen loading only on the affected thread", () => {
    mockDiscussionMutationState.resolve = {
      isPending: true,
      variables: { threadId: "thread-open-1" },
    };
    mockDiscussionMutationState.reopen = {
      isPending: true,
      variables: { threadId: "thread-resolved-2" },
    };

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        threads={[
          {
            id: "thread-open-1",
            action: "comment",
            status: "open",
            comments: [
              { id: "comment-open-1", action: "comment", comment: "A" },
            ],
          },
          {
            id: "thread-open-2",
            action: "comment",
            status: "open",
            comments: [
              { id: "comment-open-2", action: "comment", comment: "B" },
            ],
          },
          {
            id: "thread-resolved-1",
            action: "comment",
            status: "resolved",
            comments: [
              { id: "comment-resolved-1", action: "comment", comment: "C" },
            ],
          },
          {
            id: "thread-resolved-2",
            action: "comment",
            status: "resolved",
            comments: [
              { id: "comment-resolved-2", action: "comment", comment: "D" },
            ],
          },
        ]}
      />,
    );

    expect(screen.getByRole("button", { name: "Resolving..." })).toBeDisabled();
    expect(
      within(screen.getByRole("button", { name: "Resolving..." })).getByRole(
        "progressbar",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Resolve thread" }),
    ).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reopening..." })).toBeDisabled();
    expect(
      within(screen.getByRole("button", { name: "Reopening..." })).getByRole(
        "progressbar",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reopen thread" })).toBeEnabled();
  });

  it("shows reaction loading only on the clicked comment", () => {
    mockDiscussionMutationState.reaction = {
      isPending: true,
      variables: { commentId: "comment-1" },
    };

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        threads={[
          {
            id: "thread-1",
            action: "comment",
            status: "open",
            comments: [
              { id: "comment-1", action: "comment", comment: "First" },
              { id: "comment-2", action: "comment", comment: "Second" },
            ],
          },
        ]}
      />,
    );

    const updatingReactionButton = screen.getByRole("button", {
      name: "Updating reaction",
    });
    expect(updatingReactionButton).toBeDisabled();
    expect(
      within(updatingReactionButton).getByRole("progressbar"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add reaction" })).toBeEnabled();
  });

  it("shows comment submit loading on the active composer", () => {
    mockDiscussionMutationState.create = {
      isPending: true,
      variables: undefined,
    };

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
      />,
    );

    const sendButton = screen.getByRole("button", { name: "Send" });
    expect(sendButton).toBeDisabled();
    expect(within(sendButton).getByRole("progressbar")).toBeInTheDocument();
  });

  it("treats reopened threads as open action items", () => {
    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        labels={labels}
        members={annotators}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        threads={[
          {
            id: "thread-reopened",
            action: "comment",
            status: "reopened",
            comments: [
              {
                id: "comment-reopened",
                action: "comment",
                comment: "Needs another look.",
                reviewer_name: "Reviewer One",
              },
            ],
          },
        ]}
      />,
    );

    expect(screen.getByText("1 active")).toBeInTheDocument();
    expect(screen.getByText("Reopened")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Resolve thread" }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Reopen thread" }),
    ).not.toBeInTheDocument();
  });

  it("submits reviewer feedback through approve and request-changes actions", async () => {
    const user = userEvent.setup();
    const onApprove = vi.fn();
    const onReject = vi.fn();

    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
        onApprove={onApprove}
        onReject={onReject}
      />,
    );

    await user.type(
      screen.getByLabelText("Whole item feedback"),
      "needs a clearer label note",
    );
    await user.click(
      screen.getByRole("button", { name: /feedback for thumbs \/ narda/i }),
    );
    await user.type(
      screen.getByLabelText("Feedback for thumbs / Narda"),
      "thumbs value is wrong",
    );
    await user.click(screen.getByRole("button", { name: /request changes/i }));

    expect(onReject).toHaveBeenCalledWith({
      notes: "needs a clearer label note",
      labelComments: [
        {
          label_id: "label-1",
          target_annotator_id: "user-2",
          comment: "thumbs value is wrong",
        },
      ],
    });
    expect(onApprove).not.toHaveBeenCalled();
  });

  it("keeps approve separate from request-change drafts", async () => {
    const user = userEvent.setup();
    const onApprove = vi.fn();

    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
        onApprove={onApprove}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /feedback for thumbs \/ narda/i }),
    );
    await user.type(
      screen.getByLabelText("Feedback for thumbs / Narda"),
      "thumbs value is wrong",
    );

    expect(screen.getByRole("button", { name: /approve/i })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Clear" }));
    await user.click(screen.getByRole("button", { name: /approve/i }));

    expect(onApprove).toHaveBeenCalledWith({ notes: "", labelComments: [] });
  });

  it("can collect multiple targeted reviewer comments before requesting changes", async () => {
    const user = userEvent.setup();
    const onReject = vi.fn();

    render(
      <AnnotationComparisonPanel
        item={{ id: "item-1", source_type: "trace" }}
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
        onReject={onReject}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /feedback for thumbs \/ narda/i }),
    );
    expect(screen.getAllByText("trace item-1").length).toBeGreaterThan(0);
    await user.type(
      screen.getByLabelText("Feedback for thumbs / Narda"),
      "thumbs should be yes",
    );

    await user.click(
      screen.getByRole("button", { name: /feedback for cat \/ kartik/i }),
    );
    await user.type(
      screen.getByLabelText("Feedback for cat / Kartik"),
      "cat option is missing",
    );

    expect(screen.getByText("Feedback to send")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /request changes/i }));

    expect(onReject).toHaveBeenCalledWith({
      notes: "",
      labelComments: [
        {
          label_id: "label-1",
          target_annotator_id: "user-2",
          comment: "thumbs should be yes",
        },
        {
          label_id: "label-2",
          target_annotator_id: "user-1",
          comment: "cat option is missing",
        },
      ],
    });
  });

  it("keeps request actions reachable when targeted feedback drafts grow", async () => {
    const manyLabels = Array.from({ length: 6 }, (_, index) => ({
      id: `ql-many-${index + 1}`,
      label_id: `label-many-${index + 1}`,
      name: `Quality ${index + 1}`,
      type: "categorical",
      settings: { options: ["pass", "fail"] },
    }));
    const manyAnnotations = manyLabels.map((label, index) => ({
      id: `ann-review-many-${index + 1}`,
      annotator: "user-2",
      annotator_name: "Narda",
      annotator_email: "narda@example.com",
      label_id: label.label_id,
      label_type: label.type,
      label_settings: label.settings,
      value: ["pass"],
    }));

    render(
      <AnnotationComparisonPanel
        labels={manyLabels}
        annotators={annotators}
        annotations={manyAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId="user-2"
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
      />,
    );

    for (const label of manyLabels) {
      fireEvent.click(
        screen.getByRole("button", {
          name: new RegExp(`feedback for ${label.name} / narda`, "i"),
        }),
      );
      fireEvent.change(
        screen.getByLabelText(`Feedback for ${label.name} / Narda`),
        { target: { value: `adjust ${label.name}` } },
      );
    }

    await waitFor(() => {
      const actionBar = screen.getByTestId("review-action-bar");
      const summary = screen.getByTestId("review-feedback-draft-summary");
      const draftList = screen.getByTestId("review-feedback-draft-list");

      expect(actionBar).toContainElement(summary);
      expect(actionBar).toContainElement(draftList);
      expect(draftList).toHaveAttribute("data-scroll-locked", "true");
      expect(
        within(summary).getByText(`${manyLabels.length} targeted`),
      ).toBeInTheDocument();
      expect(
        within(actionBar).getByRole("button", { name: /request changes/i }),
      ).toBeEnabled();
      expect(
        within(actionBar).getByRole("button", { name: /approve/i }),
      ).toBeDisabled();
    });
  });

  it("does not offer targeted feedback for annotators without a submitted score", () => {
    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={[
          {
            id: "ann-review-only-current",
            annotator: "user-1",
            annotator_name: "Kartik",
            annotator_email: "kartik.nvj@futureagi.com",
            label_id: "label-2",
            label_type: "categorical",
            value: ["1"],
          },
        ]}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
      />,
    );

    expect(
      screen.queryByRole("button", { name: /feedback for thumbs \/ narda/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /feedback for cat \/ kartik/i }),
    ).toBeInTheDocument();
  });

  it("hides reviewer actions when the selected annotator has no submitted scores", () => {
    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={[
          {
            id: "ann-review-only-current",
            annotator: "user-1",
            annotator_name: "Kartik",
            annotator_email: "kartik.nvj@futureagi.com",
            label_id: "label-2",
            label_type: "categorical",
            value: ["1"],
          },
        ]}
        currentUserId="user-1"
        viewingAnnotatorId="user-2"
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
      />,
    );

    expect(
      screen.getByText(/Narda has not submitted annotations/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Whole item feedback"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /request changes/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /approve/i }),
    ).not.toBeInTheDocument();
  });

  it("reports reviewer draft dirty state to the workspace", async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();

    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
        onDirtyChange={onDirtyChange}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /feedback for thumbs \/ narda/i }),
    );
    await user.type(
      screen.getByLabelText("Feedback for thumbs / Narda"),
      "please fix this score",
    );

    await waitFor(() => {
      expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    });
  });

  it("clears reviewer drafts after switching annotator scope", async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();

    const { rerender } = render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
        onDirtyChange={onDirtyChange}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /feedback for thumbs \/ narda/i }),
    );
    await user.type(
      screen.getByLabelText("Feedback for thumbs / Narda"),
      "please fix this score",
    );
    expect(screen.getByText("Feedback to send")).toBeInTheDocument();

    rerender(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        annotations={reviewAnnotations}
        currentUserId="user-1"
        viewingAnnotatorId="user-1"
        queueId="queue-1"
        itemId="item-1"
        showReviewActions
        onDirtyChange={onDirtyChange}
      />,
    );

    await waitFor(() => {
      expect(screen.queryByText("Feedback to send")).not.toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: /request changes/i }),
    ).toBeDisabled();
  });

  it("separates open requested changes from addressed and resolved review activity", () => {
    render(
      <AnnotationComparisonPanel
        labels={labels}
        annotators={annotators}
        currentUserId="user-1"
        viewingAnnotatorId={ALL_ANNOTATORS}
        queueId="queue-1"
        itemId="item-1"
        reviewComments={[
          {
            id: "comment-open",
            action: "request_changes",
            blocking: false,
            thread_status: "open",
            comment: "Open score issue",
            reviewer_name: "Reviewer One",
          },
          {
            id: "comment-addressed",
            action: "request_changes",
            blocking: false,
            thread_status: "addressed",
            comment: "Addressed score issue",
            reviewer_name: "Reviewer One",
          },
          {
            id: "comment-resolved",
            action: "request_changes",
            blocking: false,
            thread_status: "resolved",
            comment: "Resolved score issue",
            reviewer_name: "Reviewer One",
          },
          {
            id: "comment-legacy",
            action: "request_changes",
            blocking: false,
            thread_status: null,
            comment: "Legacy threadless issue",
            reviewer_name: "Reviewer One",
          },
        ]}
      />,
    );

    expect(screen.getByText("Open requested changes")).toBeInTheDocument();
    expect(screen.getByText("Open score issue")).toBeInTheDocument();
    expect(screen.getByText("Legacy threadless issue")).toBeInTheDocument();
    expect(screen.getAllByText("Addressed score issue").length).toBeGreaterThan(
      0,
    );
    expect(screen.getAllByText("Resolved score issue").length).toBeGreaterThan(
      0,
    );
  });
});

// ---------------------------------------------------------------------------
// DiscussionPanel
// ---------------------------------------------------------------------------
describe("DiscussionPanel", () => {
  it("submits scoped comments with mentioned queue members", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();

    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[{ label_id: "label-1", name: "thumbs" }]}
        members={[
          {
            user_id: "user-2",
            name: "Narda",
            email: "narda@example.com",
          },
        ]}
        comments={[]}
      />,
    );

    await user.click(
      within(screen.getByRole("group", { name: "Comment scope" })).getByRole(
        "button",
        { name: "thumbs" },
      ),
    );
    await user.type(screen.getByLabelText("Comment"), "@Nar");
    await user.click(screen.getByRole("option", { name: /@Narda/i }));
    await user.type(screen.getByLabelText("Comment"), "Can you verify this?");
    await user.click(screen.getByRole("button", { name: /add comment/i }));

    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      {
        queueId: "queue-1",
        itemId: "item-1",
        comment: "@Narda Can you verify this?",
        labelId: "label-1",
        mentionedUserIds: ["user-2"],
      },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("can scope a discussion comment to one annotator without a dropdown", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();

    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[{ label_id: "label-1", name: "thumbs" }]}
        members={[
          {
            user_id: "user-2",
            name: "Narda",
            email: "narda@example.com",
          },
        ]}
        comments={[]}
        canTargetMembers
      />,
    );

    await user.click(
      within(screen.getByRole("group", { name: "Comment audience" })).getByRole(
        "button",
        { name: "@Narda" },
      ),
    );
    await user.type(screen.getByLabelText("Comment"), "Please re-check this.");
    await user.click(screen.getByRole("button", { name: /add comment/i }));

    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      expect.objectContaining({
        queueId: "queue-1",
        itemId: "item-1",
        comment: "Please re-check this.",
        targetAnnotatorId: "user-2",
        mentionedUserIds: ["user-2"],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("detects manually typed @mentions without a separate picker field", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();

    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[]}
        members={[
          {
            user_id: "user-2",
            name: "Narda",
            email: "narda@example.com",
          },
        ]}
        comments={[]}
      />,
    );

    await user.type(
      screen.getByLabelText("Comment"),
      "@narda@example.com please check this",
    );
    await user.click(screen.getByRole("button", { name: /add comment/i }));

    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      expect.objectContaining({
        comment: "@narda@example.com please check this",
        mentionedUserIds: ["user-2"],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("does not swallow Enter when typed discussion mentions have no suggestion", async () => {
    const user = userEvent.setup();

    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[]}
        members={[
          {
            user_id: "user-2",
            name: "Narda",
            email: "narda@example.com",
          },
        ]}
        comments={[]}
      />,
    );

    const commentField = screen.getByLabelText("Comment");
    await user.type(commentField, "@missing{Enter}next");

    expect(commentField).toHaveValue("@missing\nnext");
  });

  it("does not submit stale mentions after the text is edited", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();

    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[]}
        members={[
          {
            user_id: "user-2",
            name: "Narda",
            email: "narda@example.com",
          },
        ]}
        comments={[]}
      />,
    );

    const commentField = screen.getByLabelText("Comment");
    await user.type(commentField, "@Nar");
    await user.click(screen.getByRole("option", { name: /@Narda/i }));
    await user.clear(commentField);
    await user.type(commentField, "No mention here");
    await user.click(screen.getByRole("button", { name: /add comment/i }));

    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      expect.objectContaining({
        comment: "No mention here",
        mentionedUserIds: [],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("does not mention users whose aliases are only substrings", async () => {
    const user = userEvent.setup();
    mockCreateDiscussionComment.mockClear();

    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[]}
        members={[
          {
            user_id: "user-sam",
            name: "Sam",
            email: "sam@example.com",
          },
          {
            user_id: "user-samantha",
            name: "Samantha",
            email: "samantha@example.com",
          },
        ]}
        comments={[]}
      />,
    );

    await user.type(
      screen.getByLabelText("Comment"),
      "@samantha. please check this",
    );
    await user.click(screen.getByRole("button", { name: /add comment/i }));

    expect(mockCreateDiscussionComment).toHaveBeenCalledWith(
      expect.objectContaining({
        mentionedUserIds: ["user-samantha"],
      }),
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("renders mentioned people inline inside existing discussion comments", () => {
    render(
      <DiscussionPanel
        queueId="queue-1"
        itemId="item-1"
        labels={[]}
        members={[]}
        comments={[
          {
            id: "comment-1",
            action: "comment",
            comment: "@Narda please verify the score",
            reviewer_name: "Reviewer One",
            label_name: "thumbs",
            target_annotator_id: "user-2",
            target_annotator_name: "Narda",
            mentioned_users: [
              {
                id: "user-2",
                name: "Narda",
                email: "narda@example.com",
              },
            ],
          },
        ]}
      />,
    );

    expect(screen.getByText("Reviewer One")).toBeInTheDocument();
    expect(screen.getByText("thumbs / for Narda")).toBeInTheDocument();
    expect(screen.getAllByText("@Narda").length).toBeGreaterThan(0);
    expect(screen.getByText(/please verify the score/i)).toBeInTheDocument();
  });

  it("lets comment authors edit and delete their own comments", async () => {
    const user = userEvent.setup();
    mockUpdateDiscussionComment.mockClear();
    mockDeleteDiscussionComment.mockClear();
    mockUpdateDiscussionComment.mockImplementationOnce((_, options) => {
      options?.onSuccess?.();
    });

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        labels={[]}
        members={[]}
        threads={[
          {
            id: "thread-1",
            status: "open",
            comments: [
              {
                id: "comment-1",
                action: "comment",
                comment: "Original comment",
                reviewer_name: "Reviewer One",
                can_edit: true,
                can_delete: true,
              },
            ],
          },
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: /edit comment/i }));
    const editField = screen.getByDisplayValue("Original comment");
    await user.clear(editField);
    await user.type(editField, "Updated comment");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(mockUpdateDiscussionComment).toHaveBeenCalledWith(
      {
        queueId: "queue-1",
        itemId: "item-1",
        commentId: "comment-1",
        comment: "Updated comment",
        mentionedUserIds: [],
      },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );

    await user.click(screen.getByRole("button", { name: /delete comment/i }));
    expect(mockDeleteDiscussionComment).toHaveBeenCalledWith({
      queueId: "queue-1",
      itemId: "item-1",
      commentId: "comment-1",
    });
  });

  it("preserves and updates @Name mentions when editing a comment", async () => {
    const user = userEvent.setup();
    mockUpdateDiscussionComment.mockClear();
    mockUpdateDiscussionComment
      .mockImplementationOnce((_, options) => {
        options?.onSuccess?.();
      })
      .mockImplementationOnce((_, options) => {
        options?.onSuccess?.();
      });

    const members = [
      {
        user_id: "user-2",
        name: "Alice Annotator",
        email: "alice@example.com",
      },
    ];

    render(
      <CollaborationDrawer
        open
        onClose={vi.fn()}
        queueId="queue-1"
        itemId="item-1"
        itemLabel="trace item-1"
        labels={[]}
        members={members}
        threads={[
          {
            id: "thread-1",
            status: "open",
            comments: [
              {
                id: "comment-1",
                action: "comment",
                comment: "@Alice Annotator please check",
                reviewer_name: "Reviewer One",
                can_edit: true,
                can_delete: false,
                mentioned_users: [
                  {
                    id: "user-2",
                    name: "Alice Annotator",
                    email: "alice@example.com",
                  },
                ],
              },
            ],
          },
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: /edit comment/i }));
    const editField = screen.getByDisplayValue("@Alice Annotator please check");
    await user.clear(editField);
    await user.type(editField, "@Alice Annotator please check again");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(mockUpdateDiscussionComment).toHaveBeenLastCalledWith(
      {
        queueId: "queue-1",
        itemId: "item-1",
        commentId: "comment-1",
        comment: "@Alice Annotator please check again",
        mentionedUserIds: ["user-2"],
      },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );

    await user.click(screen.getByRole("button", { name: /edit comment/i }));
    const secondEditField = screen.getByDisplayValue(
      "@Alice Annotator please check",
    );
    await user.clear(secondEditField);
    await user.type(secondEditField, "Checked and looks good");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(mockUpdateDiscussionComment).toHaveBeenLastCalledWith(
      {
        queueId: "queue-1",
        itemId: "item-1",
        commentId: "comment-1",
        comment: "Checked and looks good",
        mentionedUserIds: [],
      },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });
});

// ---------------------------------------------------------------------------
// AnnotateHeader
// ---------------------------------------------------------------------------
describe("AnnotateHeader", () => {
  it("renders queue name", () => {
    render(
      <AnnotateHeader
        queueName="My Queue"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
      />,
    );
    expect(screen.getByText("My Queue")).toBeInTheDocument();
  });

  it("renders a visible back-to-queue action", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={onBack}
        onSkip={() => {}}
        isSkipping={false}
      />,
    );

    await user.click(screen.getByRole("button", { name: /back to queue/i }));
    expect(onBack).toHaveBeenCalledOnce();
  });

  it("renders progress", () => {
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
      />,
    );
    expect(screen.getByText("3/10 (30%)")).toBeInTheDocument();
  });

  it("renders comments beside progress with the active action badge", async () => {
    const user = userEvent.setup();
    const onOpenComments = vi.fn();
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        onOpenComments={onOpenComments}
        commentBadgeCount={3}
        activeCommentCount={1}
        openFeedbackCount={2}
        addressedFeedbackCount={4}
        resolvedFeedbackCount={5}
      />,
    );

    const commentsButton = screen.getByRole("button", { name: /comments/i });
    expect(screen.getByText("3")).toBeInTheDocument();
    await user.hover(commentsButton);
    expect(await screen.findByText("1 active")).toBeInTheDocument();
    expect(screen.getByText("2 open")).toBeInTheDocument();

    await user.click(commentsButton);
    expect(onOpenComments).toHaveBeenCalledOnce();
  });

  it("keeps the comments count badge readable in dark theme", () => {
    const darkTheme = createTheme({
      palette: {
        mode: "dark",
        info: { main: "#2f7cf7" },
      },
    });

    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        onOpenComments={() => {}}
        commentBadgeCount={2}
      />,
      { theme: darkTheme },
    );

    const badge = screen.getByText("2");
    const badgeStyle = window.getComputedStyle(badge);
    expect(badgeStyle.backgroundColor).toBe("rgb(47, 124, 247)");
    expect(badgeStyle.color).toBe("rgb(255, 255, 255)");
  });

  it("keeps comments available in review mode without showing Skip", async () => {
    const user = userEvent.setup();
    const onOpenComments = vi.fn();
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        isReviewMode
        isSkipDisabled
        onOpenComments={onOpenComments}
        commentBadgeCount={1}
      />,
    );

    expect(
      screen.queryByRole("button", { name: /skip/i }),
    ).not.toBeInTheDocument();
    const commentsButton = screen.getByRole("button", { name: /comments/i });
    expect(commentsButton).toBeEnabled();

    await user.click(commentsButton);
    expect(onOpenComments).toHaveBeenCalledOnce();
  });

  it("renders and toggles completed item visibility for annotators", async () => {
    const user = userEvent.setup();
    const onIncludeCompletedChange = vi.fn();
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        showCompletedToggle
        includeCompleted={false}
        onIncludeCompletedChange={onIncludeCompletedChange}
      />,
    );

    const toggle = screen.getByRole("checkbox", {
      name: /show completed items/i,
    });
    expect(screen.getByText("Show completed")).toBeInTheDocument();

    await user.click(toggle);
    expect(onIncludeCompletedChange).toHaveBeenCalledOnce();
  });

  it("can disable completed item visibility while navigation is updating", () => {
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        showCompletedToggle
        includeCompleted
        completedToggleDisabled
        onIncludeCompletedChange={() => {}}
      />,
    );

    expect(
      screen.getByRole("checkbox", { name: /show completed items/i }),
    ).toBeDisabled();
  });

  it("shows a compact completed-by-you indicator for completed items", () => {
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{ total: 10, completed: 3 }}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        isItemCompleted
        completedByCurrentUser
      />,
    );

    expect(screen.getByText("Done by you")).toBeInTheDocument();
  });

  it("renders Skip button", () => {
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{}}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
      />,
    );
    expect(screen.getByRole("button", { name: /skip/i })).toBeInTheDocument();
  });

  it("calls onSkip when Skip button clicked", async () => {
    const user = userEvent.setup();
    const onSkip = vi.fn();
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{}}
        onBack={() => {}}
        onSkip={onSkip}
        isSkipping={false}
      />,
    );
    await user.click(screen.getByRole("button", { name: /skip/i }));
    expect(onSkip).toHaveBeenCalledOnce();
  });

  it("disables Skip when isSkipping", () => {
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{}}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={true}
      />,
    );
    expect(screen.getByRole("button", { name: /skip/i })).toBeDisabled();
  });

  it("disables Skip when the item is locked", () => {
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{}}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        isSkipDisabled
      />,
    );
    expect(screen.getByRole("button", { name: /skip/i })).toBeDisabled();
  });

  it("disables Skip for completed items", async () => {
    const user = userEvent.setup();
    render(
      <AnnotateHeader
        queueName="Q"
        progress={{}}
        onBack={() => {}}
        onSkip={() => {}}
        isSkipping={false}
        isItemCompleted
      />,
    );

    const skipButton = screen.getByRole("button", { name: /skip/i });
    expect(skipButton).toBeDisabled();
    await user.hover(skipButton.closest("span"));
    expect(
      await screen.findByText("Completed items cannot be skipped"),
    ).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// AnnotateFooter
// ---------------------------------------------------------------------------
describe("AnnotateFooter", () => {
  it("renders position indicator", () => {
    render(
      <AnnotateFooter
        currentPosition={3}
        total={10}
        onPrev={() => {}}
        onNext={() => {}}
        hasPrev={true}
        hasNext={true}
      />,
    );
    // The position is rendered as "<pos> / <total>" split across spans
    // for typographic styling, so assert each part is present rather than
    // matching the full string against a single text node.
    expect(screen.getByText("3")).toBeInTheDocument();
    expect(screen.getByText("10")).toBeInTheDocument();
    expect(screen.getByText("/")).toBeInTheDocument();
  });

  it("renders Previous and Next buttons", () => {
    render(
      <AnnotateFooter
        currentPosition={1}
        total={5}
        onPrev={() => {}}
        onNext={() => {}}
        hasPrev={false}
        hasNext={true}
      />,
    );
    expect(
      screen.getByRole("button", { name: /previous/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /next/i })).toBeInTheDocument();
  });

  it("disables Previous when hasPrev=false", () => {
    render(
      <AnnotateFooter
        currentPosition={1}
        total={5}
        onPrev={() => {}}
        onNext={() => {}}
        hasPrev={false}
        hasNext={true}
      />,
    );
    expect(screen.getByRole("button", { name: /previous/i })).toBeDisabled();
  });

  it("disables Next when hasNext=false", () => {
    render(
      <AnnotateFooter
        currentPosition={5}
        total={5}
        onPrev={() => {}}
        onNext={() => {}}
        hasPrev={true}
        hasNext={false}
      />,
    );
    expect(screen.getByRole("button", { name: /next/i })).toBeDisabled();
  });

  it("calls onPrev and onNext on click", async () => {
    const user = userEvent.setup();
    const onPrev = vi.fn();
    const onNext = vi.fn();
    render(
      <AnnotateFooter
        currentPosition={3}
        total={5}
        onPrev={onPrev}
        onNext={onNext}
        hasPrev={true}
        hasNext={true}
      />,
    );
    await user.click(screen.getByRole("button", { name: /previous/i }));
    expect(onPrev).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: /next/i }));
    expect(onNext).toHaveBeenCalledOnce();
  });
});

// ---------------------------------------------------------------------------
// AnnotationHistory
// ---------------------------------------------------------------------------
describe("AnnotationHistory", () => {
  it("returns null when itemId is falsy", () => {
    const { container } = render(
      <AnnotationHistory queueId="q-1" itemId={null} />,
    );
    expect(container.innerHTML).toBe("");
  });

  it("renders collapsed by default with annotation count", () => {
    render(<AnnotationHistory queueId="q-1" itemId="item-1" />);
    expect(screen.getByText(/ANNOTATION HISTORY/)).toBeInTheDocument();
  });

  it("shows 'No annotations yet' when expanded with no data", async () => {
    const user = userEvent.setup();
    render(<AnnotationHistory queueId="q-1" itemId="item-1" />);

    await user.click(screen.getByText(/ANNOTATION HISTORY/));
    expect(screen.getByText("No annotations yet")).toBeInTheDocument();
  });

  it("renders submitted score history after the history query refetches", async () => {
    const user = userEvent.setup();
    mockUseItemAnnotations.mockReturnValue({
      data: [
        {
          id: "score-1",
          label_name: "Sentiment",
          value: "neutral",
          value_history: [
            { value: "positive", at: "2025-01-01T12:00:00Z" },
            { value: "negative", at: "2025-01-01T12:05:00Z" },
          ],
          annotator: "user-1",
          annotator_name: "Kartik",
          score_source: "human",
          created_at: "2025-01-01T12:00:00Z",
          updated_at: "2025-01-01T12:10:00Z",
        },
      ],
    });

    render(<AnnotationHistory queueId="q-1" itemId="item-1" />);

    expect(screen.getByText("ANNOTATION HISTORY (1)")).toBeInTheDocument();
    await user.click(screen.getByText(/ANNOTATION HISTORY/));
    expect(screen.getByText("Kartik")).toBeInTheDocument();
    expect(screen.getByText("Sentiment")).toBeInTheDocument();
    expect(screen.getByText("neutral")).toBeInTheDocument();
    expect(screen.getByText("Previous 1")).toBeInTheDocument();
    expect(screen.getByText("positive")).toBeInTheDocument();
    expect(screen.getByText("Previous 2")).toBeInTheDocument();
    expect(screen.getByText("negative")).toBeInTheDocument();
  });
});
