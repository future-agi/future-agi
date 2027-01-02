import EmptyState from "src/components/empty-state";
import React, {
  useState,
  useCallback,
  useEffect,
  useRef,
  useReducer,
  useMemo,
} from "react";
import { useParams, useNavigate, useSearchParams } from "react-router-dom";
import {
  Box,
  Alert,
  Button,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { LoadingScreen } from "src/components/loading-screen";
import Iconify from "src/components/iconify";
import { useSnackbar } from "notistack";
import axios from "src/utils/axios";
import { useAuthContext } from "src/auth/hooks";
import { useSocket } from "src/hooks/use-socket";
import { useQueryClient } from "@tanstack/react-query";
import {
  annotationQueueEndpoints,
  annotateKeys,
  useAnnotateDetail,
  useAnnotationQueueDetail,
  useNextItem,
  useSubmitAnnotations,
  useSubmitPairwise,
  useCompleteItem,
  useSkipItem,
  useQueueProgress,
  useReviewItem,
  useAssignQueueItems,
  useItemDiscussion,
} from "src/api/annotation-queues/annotation-queues";
import AnnotateHeader from "./annotate-header";
import AnnotateItemError from "./annotate-item-error";
import QueueLoadError, {
  isQueueUnavailable,
} from "../components/queue-load-error";
import AnnotateFooter from "./annotate-footer";
import ContentPanel from "./content-panel";
import LabelPanel from "./label-panel";
import ResizableSplit from "./resizable-split";
import AnnotationComparisonPanel from "./annotation-comparison-panel";
import PairwiseReviewPanel from "./pairwise-review-panel";
import PairwiseVotePanel from "./pairwise-vote-panel";
import { CollaborationDrawer } from "./discussion-panel";
import ItemAssignmentPanel from "./item-assignment-panel";
import { sidesSwapped, swapSides } from "./blindSides";
import {
  ALL_ANNOTATORS,
  WORKSPACE_MODES,
  annotationBelongsToCurrentUser,
  annotationSubmitSuccessMessage,
  canDiscussQueueItem,
  canReviewCurrentQueueItem,
  canUseCompletedNavigation,
  getSingleAssignedOtherAnnotatorId,
  resolveAnnotationFooterProgress,
  resolveCurrentDetailNavigation,
  resolveAnnotationWorkspaceMode,
  resolveSelectedAnnotatorScope,
} from "./annotation-view-mode";
import useKeyboardShortcuts from "./use-keyboard-shortcuts";
import {
  QUEUE_ROLES,
  hasQueueRole,
  isQueueAnnotatorRole,
  shortId,
} from "../constants";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

const MAX_HISTORY = 50;

function historyReducer(state, action) {
  switch (action.type) {
    case "init": {
      return { history: [action.id], index: 0, currentItemId: action.id };
    }
    case "push": {
      const next = [...state.history.slice(0, state.index + 1), action.id];
      if (next.length > MAX_HISTORY) next.shift();
      const newIndex = next.length - 1;
      return { history: next, index: newIndex, currentItemId: action.id };
    }
    case "prev": {
      if (state.index <= 0) return state;
      const prevIdx = state.index - 1;
      return {
        ...state,
        index: prevIdx,
        currentItemId: state.history[prevIdx],
      };
    }
    case "next": {
      if (state.index >= state.history.length - 1) return state;
      const nextIdx = state.index + 1;
      return {
        ...state,
        index: nextIdx,
        currentItemId: state.history[nextIdx],
      };
    }
    case "clear": {
      return { history: [], index: -1, currentItemId: null };
    }
    default:
      return state;
  }
}

function normalizeReviewPayload(payload) {
  if (payload && typeof payload === "object") {
    return {
      notes: payload.notes || "",
      labelComments: payload.labelComments || [],
    };
  }
  return { notes: payload || "", labelComments: [] };
}

function isDiscussionComment(comment) {
  return comment?.action === "comment";
}

function isOpenReviewStatus(status) {
  return status === "open" || status === "reopened";
}

function isBlockingReviewFeedback(comment) {
  return comment?.blocking || comment?.action === "request_changes";
}

function isOpenBlockingReviewFeedback(comment) {
  return (
    isBlockingReviewFeedback(comment) &&
    (!comment?.thread_status || isOpenReviewStatus(comment.thread_status))
  );
}

function itemContextLabel(item, itemId) {
  const sourceType =
    item?.source_type || item?.sourceType || item?.source || item?.type;
  const typeLabel = sourceType
    ? String(sourceType).replaceAll("_", " ").toLowerCase()
    : "item";
  return `${typeLabel} ${shortId(item?.id || itemId)}`;
}

function commentScopeKey(labelId, targetAnnotatorId) {
  if (labelId && targetAnnotatorId) return `${labelId}:${targetAnnotatorId}`;
  if (labelId) return `label:${labelId}`;
  return "item";
}

function queueMembershipForUser(queueDetail, currentUserId) {
  if (!queueDetail || !currentUserId) return null;
  if (
    Array.isArray(queueDetail.viewer_roles) &&
    queueDetail.viewer_roles.length > 0
  ) {
    return {
      role: queueDetail.viewer_role,
      roles: queueDetail.viewer_roles,
    };
  }
  return (queueDetail.annotators || []).find(
    (a) => String(a.user_id) === String(currentUserId),
  );
}

function queueRoleAccess(membership) {
  return {
    canReview:
      hasQueueRole(membership, QUEUE_ROLES.REVIEWER) ||
      hasQueueRole(membership, QUEUE_ROLES.MANAGER),
    canAnnotate:
      hasQueueRole(membership, QUEUE_ROLES.ANNOTATOR) ||
      hasQueueRole(membership, QUEUE_ROLES.MANAGER),
  };
}

function itemAssignedToOther({ queueDetail, detail, currentUserId }) {
  const assignedUsers = detail?.item?.assigned_users || [];
  const hasAssignments = assignedUsers.length > 0;
  const isAssignedToMe = assignedUsers.some(
    (a) => String(a.id) === String(currentUserId),
  );
  return (
    queueDetail?.auto_assign === false && hasAssignments && !isAssignedToMe
  );
}

const isPairDetail = (detail) => detail?.item?.source_type === "pairwise";

// What people handed in for the item: votes on a pair, else label answers.
// Both name their annotator, so the same rules apply to them.
function itemSubmissions(detail) {
  return (
    (isPairDetail(detail) ? detail?.pairwise_votes : detail?.annotations) || []
  );
}

function isLockedForReview({
  detail,
  requiresReview,
  isReviewMode,
  currentUserId,
}) {
  if (
    isReviewMode ||
    !requiresReview ||
    detail?.item?.review_status !== "pending_review"
  ) {
    return false;
  }

  const currentUserHasAnnotations = itemSubmissions(detail).some(
    (annotation) => String(annotation?.annotator) === String(currentUserId),
  );
  const hasOpenReworkForCurrentUser = (detail?.review_comments || []).some(
    (comment) => {
      const isOpen =
        !comment?.thread_status ||
        ["open", "reopened"].includes(comment.thread_status);
      const targetsCurrentUser =
        !comment?.target_annotator_id ||
        String(comment.target_annotator_id) === String(currentUserId);
      return (
        comment?.action === "request_changes" &&
        comment?.blocking !== false &&
        isOpen &&
        targetsCurrentUser
      );
    },
  );

  return currentUserHasAnnotations && !hasOpenReworkForCurrentUser;
}

export default function AnnotateWorkspaceView() {
  const { queueId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { user } = useAuthContext();
  const queryClient = useQueryClient();
  const { enqueueSnackbar } = useSnackbar();
  const { addMessageListener } = useSocket();
  const initialItemId = searchParams.get("itemId");

  const [navState, dispatch] = useReducer(historyReducer, {
    history: initialItemId ? [initialItemId] : [],
    index: initialItemId ? 0 : -1,
    currentItemId: initialItemId || null,
  });
  const { history: itemHistory, index: historyIndex, currentItemId } = navState;
  const [commentsOpen, setCommentsOpen] = useState(false);
  const [focusedCommentScope, setFocusedCommentScope] = useState(null);
  const focusTimeoutRef = useRef(null);

  useEffect(
    () => () => {
      window.clearTimeout(focusTimeoutRef.current);
    },
    [],
  );

  const { data: progress } = useQueueProgress(queueId, {
    staleTime: 0,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    // The queue's own read says what is wrong; this one adds no toast.
    meta: { errorHandled: true },
  });
  const {
    data: queueDetail,
    isFetching: isQueueDetailFetching,
    error: queueError,
    refetch: refetchQueueDetail,
  } = useAnnotationQueueDetail(queueId, {
    staleTime: 0,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    // Only a queue that opened is kept up to date; one that did not has its
    // own screen below, which offers to try again.
    refetchInterval: (query) => (query.state.data ? 15000 : false),
    meta: { errorHandled: true },
  });
  const currentUserId = String(
    user?.id ||
      (typeof window !== "undefined"
        ? window.sessionStorage.getItem(SS_KEY_USER_ID)
        : "") ||
      "",
  );

  const myQueueMembership = useMemo(
    () => (user ? queueMembershipForUser(queueDetail, currentUserId) : null),
    [queueDetail, user, currentUserId],
  );

  const { canReview, canAnnotate } = queueRoleAccess(myQueueMembership);
  const canManageAssignments = hasQueueRole(
    myQueueMembership,
    QUEUE_ROLES.MANAGER,
  );
  const requiresReview = queueDetail?.requires_review === true;
  const requestedMode = searchParams.get("mode");
  const workspaceMode = resolveAnnotationWorkspaceMode({
    requestedMode,
    canReview,
    canAnnotate,
  });
  const isReviewWorkspaceMode = workspaceMode === WORKSPACE_MODES.REVIEW;
  const canBrowseCompletedItems = canUseCompletedNavigation({
    isReviewMode: isReviewWorkspaceMode,
    canAnnotate,
    queueStatus: queueDetail?.status,
  });
  const includeCompletedItems =
    canBrowseCompletedItems && searchParams.get("includeCompleted") === "true";

  useEffect(() => {
    if (!queueDetail || canBrowseCompletedItems) return;
    if (searchParams.get("includeCompleted") !== "true") return;

    const nextParams = new URLSearchParams(searchParams);
    nextParams.delete("includeCompleted");
    setSearchParams(nextParams, { replace: true });
  }, [canBrowseCompletedItems, queueDetail, searchParams, setSearchParams]);
  const nextItemModeFilters = useMemo(
    () =>
      isReviewWorkspaceMode
        ? {
            viewMode: "review",
            ...(requiresReview
              ? { reviewStatus: "pending_review" }
              : { includeCompleted: true }),
          }
        : requiresReview
          ? {
              excludeReviewStatus: "pending_review",
              includeCompleted: includeCompletedItems,
            }
          : { includeCompleted: includeCompletedItems },
    [isReviewWorkspaceMode, requiresReview, includeCompletedItems],
  );
  const navigationModeParams = useMemo(
    () =>
      isReviewWorkspaceMode
        ? {
            view_mode: "review",
            ...(requiresReview
              ? { review_status: "pending_review" }
              : { include_completed: true }),
          }
        : requiresReview
          ? {
              exclude_review_status: "pending_review",
              ...(includeCompletedItems ? { include_completed: true } : {}),
            }
          : includeCompletedItems
            ? { include_completed: true }
            : {},
    [isReviewWorkspaceMode, requiresReview, includeCompletedItems],
  );
  const openOnlyNavigationParams = useMemo(
    () =>
      !isReviewWorkspaceMode && requiresReview
        ? { exclude_review_status: "pending_review" }
        : {},
    [isReviewWorkspaceMode, requiresReview],
  );
  const isResolvingInitialItem = !initialItemId && !currentItemId;

  // Fetch next item on mount (only if no specific item was requested).
  const {
    data: nextItemData,
    isLoading: nextLoading,
    isFetching: nextFetching,
    isFetchedAfterMount: nextFetchedAfterMount,
  } = useNextItem(queueId, {
    ...nextItemModeFilters,
    enabled: isResolvingInitialItem && !!queueDetail,
  });
  const isInitialItemLoading =
    isResolvingInitialItem &&
    (nextLoading || nextFetching || !nextFetchedAfterMount);

  // Set initial item from next-item query.
  useEffect(() => {
    if (
      isResolvingInitialItem &&
      nextFetchedAfterMount &&
      !nextFetching &&
      nextItemData?.id
    ) {
      dispatch({ type: "init", id: nextItemData.id });
    }
  }, [
    isResolvingInitialItem,
    nextFetchedAfterMount,
    nextFetching,
    nextItemData?.id,
  ]);

  const queueAnnotators = useMemo(
    () => (queueDetail?.annotators || []).filter(isQueueAnnotatorRole),
    [queueDetail?.annotators],
  );
  const queueMembers = useMemo(
    () => queueDetail?.annotators || [],
    [queueDetail?.annotators],
  );

  const [viewingAnnotatorId, setViewingAnnotatorId] = useState(null);

  useEffect(() => {
    if (!queueDetail) return;
    if (
      isReviewWorkspaceMode &&
      canReview &&
      currentUserId &&
      !viewingAnnotatorId
    ) {
      setViewingAnnotatorId(ALL_ANNOTATORS);
    } else if (
      !isReviewWorkspaceMode &&
      viewingAnnotatorId === ALL_ANNOTATORS
    ) {
      setViewingAnnotatorId(null);
    }
  }, [
    isReviewWorkspaceMode,
    canReview,
    currentUserId,
    queueDetail,
    viewingAnnotatorId,
  ]);

  const isViewingAllAnnotators =
    isReviewWorkspaceMode && viewingAnnotatorId === ALL_ANNOTATORS;
  const { scopedAnnotatorId, isViewingOtherAnnotator } = useMemo(
    () =>
      resolveSelectedAnnotatorScope({
        canReview,
        viewingAnnotatorId,
        currentUserId,
      }),
    [canReview, viewingAnnotatorId, currentUserId],
  );
  const detailEnabled =
    !!queueId &&
    !!currentItemId &&
    !!queueDetail &&
    (!isReviewWorkspaceMode || !!viewingAnnotatorId);

  // Reviewers/managers default to a comparison view. When a single annotator
  // is selected, request that annotator only so values never merge into one
  // editable form.
  // Detail's next/prev item IDs gate the pager buttons; keep them over the same
  // set the keyboard walks (completed items are navigable in View submissions).
  const detailIncludeCompleted =
    isReviewWorkspaceMode && !requiresReview ? true : includeCompletedItems;
  const {
    data: detail,
    isLoading: detailLoading,
    isFetching: detailFetching,
    error: detailError,
    refetch: refetchAnnotateDetail,
  } = useAnnotateDetail(queueId, currentItemId, {
    annotatorId: scopedAnnotatorId,
    includeCompleted: detailIncludeCompleted,
    viewMode: isReviewWorkspaceMode ? "review" : undefined,
    reviewStatus:
      isReviewWorkspaceMode && requiresReview ? "pending_review" : undefined,
    excludeReviewStatus:
      !isReviewWorkspaceMode && requiresReview ? "pending_review" : undefined,
    reserve: !isReviewWorkspaceMode && queueDetail?.annotations_required === 1,
    enabled: detailEnabled,
    // Persistent workspace error states own these failures, not a transient toast.
    meta: { errorHandled: true },
    staleTime: 0,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  });
  const detailNavigationScopeKey = useMemo(
    () =>
      JSON.stringify({
        itemId: currentItemId || null,
        annotatorId: scopedAnnotatorId || null,
        mode: workspaceMode,
        includeCompleted: detailIncludeCompleted,
        params: navigationModeParams,
      }),
    [
      currentItemId,
      scopedAnnotatorId,
      workspaceMode,
      detailIncludeCompleted,
      navigationModeParams,
    ],
  );
  const [loadedDetailNavigationScopeKey, setLoadedDetailNavigationScopeKey] =
    useState(null);
  useEffect(() => {
    if (!detail) {
      setLoadedDetailNavigationScopeKey(null);
      return;
    }
    if (!detailFetching) {
      setLoadedDetailNavigationScopeKey(detailNavigationScopeKey);
    }
  }, [detail, detailFetching, detailNavigationScopeKey]);
  const detailNavigation = resolveCurrentDetailNavigation({
    detail,
    currentItemId,
    detailFetching,
    loadedScopeKey: loadedDetailNavigationScopeKey,
    currentScopeKey: detailNavigationScopeKey,
  });
  const { data: liveDiscussion } = useItemDiscussion(queueId, currentItemId, {
    // Wait for this item's detail before polling a discussion we may not access.
    enabled:
      detailEnabled && detail?.item?.id === currentItemId && !detailError,
    refetchInterval: commentsOpen ? 3000 : 10000,
    refetchIntervalInBackground: false,
  });

  useEffect(() => {
    if (!addMessageListener || !queueId || !currentItemId) {
      return undefined;
    }

    return addMessageListener((message) => {
      if (message?.type !== "annotation_discussion_updated") {
        return;
      }
      const data = message.data || {};
      if (
        String(data.queue_id) !== String(queueId) ||
        String(data.item_id) !== String(currentItemId)
      ) {
        return;
      }
      queryClient.invalidateQueries({
        queryKey: annotateKeys.discussion(queueId, currentItemId),
      });
    });
  }, [addMessageListener, currentItemId, queueId, queryClient]);

  const lastLoadedAnnotatorIdRef = useRef(null);
  useEffect(() => {
    if (detail && !detailFetching) {
      lastLoadedAnnotatorIdRef.current = scopedAnnotatorId || null;
    }
  }, [detail, detailFetching, scopedAnnotatorId]);

  const isAnnotatorSwitchPending =
    detailFetching &&
    !!scopedAnnotatorId &&
    !!lastLoadedAnnotatorIdRef.current &&
    String(lastLoadedAnnotatorIdRef.current) !== String(scopedAnnotatorId);

  // Prefetch adjacent items for instant navigation
  useEffect(() => {
    if (!detailNavigation.isCurrent || !queueId) return;
    const nextId = detailNavigation.nextItemId;
    const prevId = detailNavigation.prevItemId;
    const prefetchParams = {
      ...(scopedAnnotatorId ? { annotator_id: scopedAnnotatorId } : {}),
      ...navigationModeParams,
    };
    const requestOptions = Object.keys(prefetchParams).length
      ? { params: prefetchParams }
      : undefined;
    const detailFilters = Object.keys(navigationModeParams).length
      ? navigationModeParams
      : undefined;
    if (nextId) {
      queryClient.prefetchQuery({
        queryKey: annotateKeys.detail(
          queueId,
          nextId,
          scopedAnnotatorId,
          detailFilters,
        ),
        queryFn: () =>
          axios.get(
            annotationQueueEndpoints.annotateDetail(queueId, nextId),
            requestOptions,
          ),
        staleTime: 1000 * 60 * 2,
      });
    }
    if (prevId) {
      queryClient.prefetchQuery({
        queryKey: annotateKeys.detail(
          queueId,
          prevId,
          scopedAnnotatorId,
          detailFilters,
        ),
        queryFn: () =>
          axios.get(
            annotationQueueEndpoints.annotateDetail(queueId, prevId),
            requestOptions,
          ),
        staleTime: 1000 * 60 * 2,
      });
    }
  }, [
    detailNavigation.isCurrent,
    detailNavigation.nextItemId,
    detailNavigation.prevItemId,
    queueId,
    queryClient,
    scopedAnnotatorId,
    includeCompletedItems,
    navigationModeParams,
  ]);

  const labelPanelRef = useRef(null);
  const isDirtyRef = useRef(false);
  const handleDirtyChange = useCallback((dirty) => {
    isDirtyRef.current = dirty;
  }, []);
  const confirmDiscardUnsaved = useCallback((message) => {
    if (!isDirtyRef.current) return true;
    const canDiscard = window.confirm(
      message || "You have unsaved changes. Continue anyway?",
    );
    if (canDiscard) isDirtyRef.current = false;
    return canDiscard;
  }, []);

  const { mutate: submitAnnotations, isPending: isSubmitting } =
    useSubmitAnnotations();
  const { mutate: submitVote, isPending: isVoting } = useSubmitPairwise();
  const { mutate: completeItem, isPending: isCompleting } = useCompleteItem();
  const { mutate: skipItem, isPending: isSkipping } = useSkipItem();
  const { mutate: reviewItem, isPending: isReviewing } = useReviewItem();
  const { mutate: assignItems, isPending: isAssigningItem } =
    useAssignQueueItems();

  const isPendingReview = detail?.item?.review_status === "pending_review";
  const isPairwiseItem = isPairDetail(detail);
  // The last item stays on screen while the next one loads. A vote or a review
  // names the next one, so neither is taken until it is shown.
  const isShownItemStale =
    String(detail?.item?.id || "") !== String(currentItemId || "");
  const submissions = itemSubmissions(detail);
  // A blind review's A and B are the places on the page, not the runs that the
  // stored answers name: exchanged here on the way in, and again on submit.
  const swapped = sidesSwapped(detail?.item);
  const shownAnnotations = useMemo(() => {
    const annotations = detail?.annotations || [];
    return swapped ? swapSides(annotations) : annotations;
  }, [detail?.annotations, swapped]);
  const hasSubmittedAnnotations = submissions.length > 0;
  const canReviewCurrentItem = canReviewCurrentQueueItem({
    item: detail?.item,
    annotations: submissions,
    currentUserId,
    isReviewMode: isReviewWorkspaceMode,
  });
  const hasOwnSubmittedReviewAnnotation =
    isReviewWorkspaceMode &&
    isPendingReview &&
    hasSubmittedAnnotations &&
    !canReviewCurrentItem;
  const isCurrentItemCompleted = detail?.item?.status === "completed";
  const completedByCurrentUser =
    !isReviewWorkspaceMode && isCurrentItemCompleted && hasSubmittedAnnotations;
  const showReviewActions = canReviewCurrentItem;
  const isAnnotateLockedForReview = isLockedForReview({
    detail,
    requiresReview,
    isReviewMode: isReviewWorkspaceMode,
    currentUserId,
  });

  // Item is explicitly assigned to someone else (only blocks in manual-assignment mode)
  const assignedUsers = detail?.item?.assigned_users || [];
  const hasAssignments = assignedUsers.length > 0;
  const isAssignedToMe = assignedUsers.some(
    (a) => String(a.id) === currentUserId,
  );
  const isManualAssignment = queueDetail?.auto_assign === false;
  const assignedToName =
    hasAssignments && !isAssignedToMe
      ? assignedUsers
          .map((a) => a.name)
          .filter(Boolean)
          .join(", ") || "other annotators"
      : null;
  // Unassigned manual items are claimable. Only explicitly assigned-to-other
  // items should become read-only/blocked in the annotate workspace.
  const cannotAnnotate = itemAssignedToOther({
    queueDetail,
    detail,
    currentUserId,
  });
  // Reviewers/managers see assigned-to-other items in read-only mode (when
  // not actively reviewing). Other members are fully blocked.
  const isViewOnlyForReviewer =
    !isReviewWorkspaceMode && canReview && cannotAnnotate;
  const isBlockedAssignedToOther =
    !isReviewWorkspaceMode && !canReview && cannotAnnotate;
  const canDiscuss = canDiscussQueueItem({
    canAnnotate,
    canReview,
    isBlockedAssignedToOther,
  });
  // Backwards-compatible flag passed to header for disabling Skip.
  const isAssignedToOther = !isReviewWorkspaceMode && cannotAnnotate;
  const isReservationConflict =
    detailError?.statusCode === 409 ||
    detailError?.response?.status === 409 ||
    detailError?.code === "item_reserved" ||
    detailError?.response?.data?.code === "item_reserved";
  const effectiveQueueStatus = detail?.queue?.status || queueDetail?.status;
  const canUseCompletedControls = canUseCompletedNavigation({
    isReviewMode: isReviewWorkspaceMode,
    canAnnotate,
    queueStatus: effectiveQueueStatus,
  });
  const labelPanelReadOnly =
    !canAnnotate ||
    isViewOnlyForReviewer ||
    isViewingOtherAnnotator ||
    isAnnotatorSwitchPending ||
    isAnnotateLockedForReview;
  const labelPanelReadOnlyReason = isAnnotatorSwitchPending
    ? "Loading selected annotator..."
    : isAnnotateLockedForReview
      ? "This item is waiting for review. It can be edited after a reviewer requests changes."
      : isViewingOtherAnnotator
        ? "Viewing another annotator's submissions (read only)"
        : isViewOnlyForReviewer
          ? `Assigned to ${assignedToName || "another annotator"} — view only`
          : !canAnnotate
            ? "You do not have annotator access for this queue"
            : null;

  const isSubmittingRef = useRef(false);
  const lastAnnotateItemIdRef = useRef(null);
  const [isChangingCompletedVisibility, setIsChangingCompletedVisibility] =
    useState(false);

  useEffect(() => {
    if (
      isReviewWorkspaceMode ||
      lastAnnotateItemIdRef.current === currentItemId
    ) {
      return;
    }
    lastAnnotateItemIdRef.current = currentItemId;
    if (viewingAnnotatorId !== null) {
      setViewingAnnotatorId(null);
    }
  }, [currentItemId, isReviewWorkspaceMode, viewingAnnotatorId]);

  useEffect(() => {
    if (
      isReviewWorkspaceMode ||
      !canReview ||
      !cannotAnnotate ||
      viewingAnnotatorId
    ) {
      return;
    }

    const assignedAnnotatorId = getSingleAssignedOtherAnnotatorId(
      detail?.item?.assigned_users,
      currentUserId,
    );
    if (assignedAnnotatorId) {
      setViewingAnnotatorId(assignedAnnotatorId);
    }
  }, [
    canReview,
    cannotAnnotate,
    currentUserId,
    detail?.item?.assigned_users,
    isReviewWorkspaceMode,
    viewingAnnotatorId,
  ]);

  const handleViewingAnnotatorChange = useCallback(
    (id) => {
      const nextAnnotatorId = id || ALL_ANNOTATORS;
      if (String(nextAnnotatorId) === String(viewingAnnotatorId || "")) {
        return;
      }
      if (
        !confirmDiscardUnsaved(
          "You have unsaved changes. Switch annotator anyway?",
        )
      ) {
        return;
      }
      setViewingAnnotatorId(nextAnnotatorId);
    },
    [viewingAnnotatorId, confirmDiscardUnsaved],
  );

  const handleAssignCurrentItem = useCallback(
    ({ itemIds, userIds, action }) => {
      assignItems({
        queueId,
        itemIds,
        userIds,
        action,
        assignees: queueAnnotators,
      });
    },
    [assignItems, queueAnnotators, queueId],
  );

  const handleWorkspaceModeChange = useCallback(
    (_, nextMode) => {
      if (!nextMode || nextMode === workspaceMode) return;
      if (
        !confirmDiscardUnsaved("You have unsaved changes. Switch mode anyway?")
      ) {
        return;
      }
      const nextParams = new URLSearchParams(searchParams);
      nextParams.set("mode", nextMode);
      nextParams.delete("itemId");
      if (nextMode === WORKSPACE_MODES.REVIEW) {
        nextParams.delete("includeCompleted");
      } else {
        setViewingAnnotatorId(null);
      }
      setSearchParams(nextParams, { replace: true });
      isDirtyRef.current = false;
      dispatch({ type: "clear" });
    },
    [workspaceMode, searchParams, setSearchParams, confirmDiscardUnsaved],
  );

  const handleIncludeCompletedChange = useCallback(
    async (event) => {
      const nextIncludeCompleted = Boolean(event?.target?.checked);

      if (
        !canUseCompletedControls ||
        isAssignedToOther ||
        isAnnotateLockedForReview ||
        isAnnotatorSwitchPending
      ) {
        return;
      }

      if (
        !confirmDiscardUnsaved(
          "You have unsaved changes. Change navigation mode anyway?",
        )
      ) {
        return;
      }

      setIsChangingCompletedVisibility(true);
      try {
        const [freshQueueResult, freshDetailResult] = await Promise.all([
          refetchQueueDetail(),
          detailEnabled
            ? refetchAnnotateDetail()
            : Promise.resolve({ data: detail }),
        ]);
        const freshQueueDetail = freshQueueResult?.data || queueDetail;
        const freshDetail = freshDetailResult?.data || detail;
        const freshMembership = queueMembershipForUser(
          freshQueueDetail,
          currentUserId,
        );
        const { canReview: freshCanReview, canAnnotate: freshCanAnnotate } =
          queueRoleAccess(freshMembership);
        const freshMode = resolveAnnotationWorkspaceMode({
          requestedMode,
          canReview: freshCanReview,
          canAnnotate: freshCanAnnotate,
        });
        const freshIsReviewMode = freshMode === WORKSPACE_MODES.REVIEW;
        const freshQueueStatus =
          freshDetail?.queue?.status || freshQueueDetail?.status;
        const freshCanBrowseCompleted = canUseCompletedNavigation({
          isReviewMode: freshIsReviewMode,
          canAnnotate: freshCanAnnotate,
          queueStatus: freshQueueStatus,
        });
        const freshAssignedToOther = itemAssignedToOther({
          queueDetail: freshQueueDetail,
          detail: freshDetail,
          currentUserId,
        });
        const freshLockedForReview = isLockedForReview({
          detail: freshDetail,
          requiresReview: freshQueueDetail?.requires_review === true,
          isReviewMode: freshIsReviewMode,
          currentUserId,
        });

        if (
          !freshCanBrowseCompleted ||
          freshAssignedToOther ||
          freshLockedForReview
        ) {
          const refreshedParams = new URLSearchParams(searchParams);
          refreshedParams.delete("includeCompleted");
          setSearchParams(refreshedParams, { replace: true });
          enqueueSnackbar("Queue access changed. Refreshed navigation state.", {
            variant: "info",
          });
          setIsChangingCompletedVisibility(false);
          return;
        }
      } catch (err) {
        enqueueSnackbar(
          err?.response?.data?.detail ||
            err?.message ||
            "Couldn't refresh queue access before changing completed visibility.",
          { variant: "error" },
        );
        setIsChangingCompletedVisibility(false);
        return;
      }

      const nextParams = new URLSearchParams(searchParams);
      if (nextIncludeCompleted) {
        nextParams.set("includeCompleted", "true");
      } else {
        nextParams.delete("includeCompleted");
      }
      if (currentItemId) {
        nextParams.set("itemId", currentItemId);
      } else {
        nextParams.delete("itemId");
      }
      setSearchParams(nextParams, { replace: true });
      isDirtyRef.current = false;

      if (nextIncludeCompleted || !currentItemId) {
        if (currentItemId) {
          dispatch({ type: "init", id: currentItemId });
        } else {
          dispatch({ type: "clear" });
        }
        setIsChangingCompletedVisibility(false);
        return;
      }

      // Leaving "Show completed" should also leave the all-items browsing
      // history. Otherwise a completed item visited while the toggle was on
      // remains reachable through local Previous/Next even though the mode now
      // says completed work is hidden.
      if (detail?.item?.status !== "completed") {
        dispatch({ type: "init", id: currentItemId });
        setIsChangingCompletedVisibility(false);
        return;
      }

      try {
        const nextRes = await axios.get(
          annotationQueueEndpoints.nextItem(queueId),
          {
            params: {
              exclude: currentItemId,
              ...openOnlyNavigationParams,
            },
          },
        );
        const nextItem =
          nextRes?.data?.data?.item ||
          nextRes?.data?.result?.item ||
          nextRes?.data?.item;
        if (nextItem?.id) {
          const itemParams = new URLSearchParams(nextParams);
          itemParams.set("itemId", nextItem.id);
          setSearchParams(itemParams, { replace: true });
          dispatch({ type: "init", id: nextItem.id });
          return;
        }

        const prevRes = await axios.get(
          annotationQueueEndpoints.nextItem(queueId),
          {
            params: {
              before: currentItemId,
              ...openOnlyNavigationParams,
            },
          },
        );
        const prevItem =
          prevRes?.data?.data?.item ||
          prevRes?.data?.result?.item ||
          prevRes?.data?.item;
        if (prevItem?.id) {
          const itemParams = new URLSearchParams(nextParams);
          itemParams.set("itemId", prevItem.id);
          setSearchParams(itemParams, { replace: true });
          dispatch({ type: "init", id: prevItem.id });
        } else {
          const emptyParams = new URLSearchParams(nextParams);
          emptyParams.delete("itemId");
          setSearchParams(emptyParams, { replace: true });
          dispatch({ type: "clear" });
        }
      } catch (err) {
        enqueueSnackbar(
          err?.response?.data?.detail ||
            err?.message ||
            "Couldn't update completed item visibility.",
          { variant: "error" },
        );
      } finally {
        setIsChangingCompletedVisibility(false);
      }
    },
    [
      canUseCompletedControls,
      isAssignedToOther,
      isAnnotateLockedForReview,
      isAnnotatorSwitchPending,
      refetchQueueDetail,
      detailEnabled,
      refetchAnnotateDetail,
      detail,
      queueDetail,
      currentUserId,
      requestedMode,
      searchParams,
      setSearchParams,
      confirmDiscardUnsaved,
      currentItemId,
      queueId,
      openOnlyNavigationParams,
      enqueueSnackbar,
    ],
  );

  useEffect(() => {
    if (!queueDetail || canUseCompletedControls) return;
    if (searchParams.get("includeCompleted") !== "true") return;

    const nextParams = new URLSearchParams(searchParams);
    nextParams.delete("includeCompleted");
    setSearchParams(nextParams, { replace: true });
  }, [canUseCompletedControls, queueDetail, searchParams, setSearchParams]);

  const openNextAfterSubmit = useCallback(
    (data) => {
      isSubmittingRef.current = false;
      isDirtyRef.current = false;
      const result = data?.data?.result || data?.data;
      const nextItem = result?.nextItem || result?.next_item;
      enqueueSnackbar(
        annotationSubmitSuccessMessage({
          requiresReview,
          hasNextItem: Boolean(nextItem?.id),
        }),
        { variant: "success" },
      );
      if (nextItem?.id) {
        dispatch({ type: "push", id: nextItem.id });
      } else {
        navigate(`/dashboard/annotations/queues/${queueId}`);
      }
    },
    [enqueueSnackbar, navigate, queueId, requiresReview],
  );

  // One request saves the vote, completes the pair and names the next one.
  const handleVote = useCallback(
    ({ choice, comment }) => {
      if (!currentItemId || isSubmittingRef.current) return;
      isSubmittingRef.current = true;
      submitVote(
        {
          queueId,
          itemId: currentItemId,
          choice,
          comment,
          exclude: itemHistory,
          excludeReviewStatus: requiresReview ? "pending_review" : undefined,
          includeCompleted: includeCompletedItems,
        },
        {
          onSuccess: openNextAfterSubmit,
          onError: () => {
            isSubmittingRef.current = false;
          },
        },
      );
    },
    [
      currentItemId,
      includeCompletedItems,
      itemHistory,
      openNextAfterSubmit,
      queueId,
      requiresReview,
      submitVote,
    ],
  );

  const handleSubmitAndNext = useCallback(
    ({ annotations, notes, itemNotes }) => {
      if (!currentItemId || isSubmittingRef.current) return;
      isSubmittingRef.current = true;

      // First submit, then complete
      submitAnnotations(
        {
          queueId,
          itemId: currentItemId,
          annotations: swapped
            ? swapSides(annotations, detail?.labels)
            : annotations,
          notes,
          itemNotes,
        },
        {
          onSuccess: () => {
            isDirtyRef.current = false;
            completeItem(
              {
                queueId,
                itemId: currentItemId,
                exclude: itemHistory,
                excludeReviewStatus: requiresReview
                  ? "pending_review"
                  : undefined,
                includeCompleted: includeCompletedItems,
              },
              {
                onSuccess: openNextAfterSubmit,
                onError: () => {
                  isSubmittingRef.current = false;
                },
              },
            );
          },
          onError: () => {
            isSubmittingRef.current = false;
          },
        },
      );
    },
    [
      queueId,
      currentItemId,
      detail?.labels,
      swapped,
      itemHistory,
      submitAnnotations,
      completeItem,
      openNextAfterSubmit,
      requiresReview,
      includeCompletedItems,
    ],
  );

  const isSkipBlocked =
    isReviewWorkspaceMode ||
    !canAnnotate ||
    isAssignedToOther ||
    isReservationConflict ||
    isAnnotateLockedForReview ||
    isChangingCompletedVisibility;

  const handleSkip = useCallback(() => {
    if (!currentItemId || isSkipBlocked) return;
    skipItem(
      {
        queueId,
        itemId: currentItemId,
        exclude: itemHistory,
        excludeReviewStatus: requiresReview ? "pending_review" : undefined,
        includeCompleted: includeCompletedItems,
      },
      {
        onSuccess: (data) => {
          const result = data?.data?.result || data?.data;
          const nextItem = result?.nextItem || result?.next_item;
          if (nextItem?.id) {
            dispatch({ type: "push", id: nextItem.id });
          } else {
            dispatch({ type: "clear" });
          }
        },
      },
    );
  }, [
    queueId,
    currentItemId,
    itemHistory,
    skipItem,
    requiresReview,
    isSkipBlocked,
    includeCompletedItems,
  ]);

  const handleReviewSuccess = useCallback(
    (data) => {
      isDirtyRef.current = false;
      const result = data?.data?.result || data?.data;
      const nextItem = result?.nextItem || result?.next_item;
      if (nextItem?.id) {
        dispatch({ type: "push", id: nextItem.id });
      } else {
        navigate(`/dashboard/annotations/queues/${queueId}`);
      }
    },
    [navigate, queueId],
  );

  const handleApprove = useCallback(
    (payload) => {
      const { notes, labelComments } = normalizeReviewPayload(payload);
      reviewItem(
        {
          queueId,
          itemId: currentItemId,
          action: "approve",
          notes,
          labelComments,
        },
        {
          onSuccess: handleReviewSuccess,
        },
      );
    },
    [queueId, currentItemId, reviewItem, handleReviewSuccess],
  );

  const handleReject = useCallback(
    (payload) => {
      const { notes, labelComments } = normalizeReviewPayload(payload);
      reviewItem(
        {
          queueId,
          itemId: currentItemId,
          action: "request_changes",
          notes,
          labelComments,
        },
        {
          onSuccess: handleReviewSuccess,
        },
      );
    },
    [queueId, currentItemId, reviewItem, handleReviewSuccess],
  );

  const handleBack = useCallback(() => {
    if (!confirmDiscardUnsaved("You have unsaved changes. Leave anyway?"))
      return;
    navigate(`/dashboard/annotations/queues/${queueId}`);
  }, [navigate, queueId, confirmDiscardUnsaved]);

  const [isFetchingPrev, setIsFetchingPrev] = useState(false);
  // Direction of the in-flight navigation, so the footer can show the spinner
  // in place of the arrow being navigated toward while its detail loads.
  const [navDirection, setNavDirection] = useState(null);

  const handlePrev = useCallback(async () => {
    if (isChangingCompletedVisibility) return;
    if (!confirmDiscardUnsaved("You have unsaved changes. Load another item?"))
      return;
    if (historyIndex > 0) {
      setNavDirection("prev");
      dispatch({ type: "prev" });
      return;
    }
    // Fetch previous item by order from the API
    if (isFetchingPrev || !currentItemId) return;
    setIsFetchingPrev(true);
    try {
      const res = await axios.get(annotationQueueEndpoints.nextItem(queueId), {
        params: { before: currentItemId, ...navigationModeParams },
      });
      const prevItem =
        res?.data?.data?.item || res?.data?.result?.item || res?.data?.item;
      if (prevItem?.id) {
        setNavDirection("prev");
        dispatch({ type: "init", id: prevItem.id });
      }
    } catch (err) {
      // Aborts (from rapid Prev/Next clicks) are expected — only surface
      // real failures so the user knows the action didn't go through.
      if (err?.name !== "CanceledError" && err?.code !== "ERR_CANCELED") {
        enqueueSnackbar(
          err?.response?.data?.detail ||
            err?.message ||
            "Couldn't load previous item.",
          { variant: "error" },
        );
      }
    } finally {
      setIsFetchingPrev(false);
    }
  }, [
    historyIndex,
    currentItemId,
    queueId,
    isFetchingPrev,
    enqueueSnackbar,
    navigationModeParams,
    confirmDiscardUnsaved,
    isChangingCompletedVisibility,
  ]);

  const [isFetchingNext, setIsFetchingNext] = useState(false);
  const nextAbortRef = useRef(null);

  // Cleanup abort controller on unmount
  useEffect(() => () => nextAbortRef.current?.abort(), []);

  const handleNext = useCallback(async () => {
    if (isChangingCompletedVisibility) return;
    if (!confirmDiscardUnsaved("You have unsaved changes. Load another item?"))
      return;
    // If there are forward items in history, navigate to them
    if (historyIndex < itemHistory.length - 1) {
      setNavDirection("next");
      dispatch({ type: "next" });
      return;
    }

    if (detailNavigation.nextItemId) {
      setNavDirection("next");
      dispatch({ type: "push", id: detailNavigation.nextItemId });
      return;
    }

    if (isFetchingNext) return;
    setIsFetchingNext(true);
    nextAbortRef.current?.abort();
    const controller = new AbortController();
    nextAbortRef.current = controller;
    try {
      const res = await axios.get(annotationQueueEndpoints.nextItem(queueId), {
        params: { exclude: itemHistory.join(","), ...navigationModeParams },
        signal: controller.signal,
      });
      const nextItem =
        res?.data?.data?.item || res?.data?.result?.item || res?.data?.item;
      if (nextItem?.id) {
        setNavDirection("next");
        dispatch({ type: "push", id: nextItem.id });
      }
    } catch (err) {
      // Aborts (from rapid Prev/Next clicks) are expected and silent.
      // 404 means "no more items" — also expected, button just stays
      // disabled. Any other error gets surfaced so the user isn't left
      // wondering why nothing happened.
      const status = err?.response?.status;
      const isAbort =
        err?.name === "CanceledError" || err?.code === "ERR_CANCELED";
      if (!isAbort && status !== 404) {
        enqueueSnackbar(
          err?.response?.data?.detail ||
            err?.message ||
            "Couldn't load next item.",
          { variant: "error" },
        );
      }
    } finally {
      setIsFetchingNext(false);
    }
  }, [
    historyIndex,
    itemHistory,
    queueId,
    isFetchingNext,
    enqueueSnackbar,
    detailNavigation.nextItemId,
    navigationModeParams,
    confirmDiscardUnsaved,
    isChangingCompletedVisibility,
  ]);

  const handleKeyboardSubmit = useCallback(() => {
    if (
      isViewOnlyForReviewer ||
      isBlockedAssignedToOther ||
      isViewingAllAnnotators ||
      isViewingOtherAnnotator ||
      isAnnotatorSwitchPending ||
      isAnnotateLockedForReview ||
      isChangingCompletedVisibility
    )
      return;
    labelPanelRef.current?.submit();
  }, [
    isViewOnlyForReviewer,
    isBlockedAssignedToOther,
    isViewingAllAnnotators,
    isViewingOtherAnnotator,
    isAnnotatorSwitchPending,
    isAnnotateLockedForReview,
    isChangingCompletedVisibility,
  ]);

  // Keyed on currentItemId too: navigating to a cached item never toggles
  // detailFetching, so on that alone navDirection would stay stale.
  useEffect(() => {
    if (!detailFetching) setNavDirection(null);
  }, [detailFetching, currentItemId]);

  const canNavigatePrev =
    historyIndex > 0 || Boolean(detailNavigation.prevItemId);
  const canNavigateNext =
    historyIndex < itemHistory.length - 1 ||
    Boolean(detailNavigation.nextItemId);
  const isLoadingPrevNav =
    isFetchingPrev ||
    isChangingCompletedVisibility ||
    (detailFetching && navDirection === "prev");
  const isLoadingNextNav =
    isFetchingNext ||
    isChangingCompletedVisibility ||
    (detailFetching && navDirection === "next");

  useKeyboardShortcuts({
    onSubmit: handleKeyboardSubmit,
    onSkip: handleSkip,
    onPrev: handlePrev,
    onNext: handleNext,
    onEscape: handleBack,
    canPrev: canNavigatePrev,
    canNext: canNavigateNext,
  });

  const isInitialDetailLoading =
    detailEnabled && !detail && (detailLoading || detailFetching);
  const isWaitingForAnnotatorSelection =
    !!queueDetail && isReviewWorkspaceMode && !viewingAnnotatorId;
  const reviewComments =
    liveDiscussion?.review_comments || detail?.review_comments || [];
  const reviewThreads =
    liveDiscussion?.review_threads || detail?.review_threads || [];
  const decisionReviewComments = reviewComments.filter(
    (comment) => !isDiscussionComment(comment),
  );
  const activeDiscussionCount =
    reviewThreads.filter(
      (thread) => thread?.action === "comment" && thread?.status !== "resolved",
    ).length ||
    reviewComments.filter(
      (comment) =>
        isDiscussionComment(comment) &&
        (!comment?.thread_status || comment.thread_status !== "resolved"),
    ).length;
  const openBlockingFeedbackCount = decisionReviewComments.filter(
    isOpenBlockingReviewFeedback,
  ).length;
  const addressedFeedbackCount = decisionReviewComments.filter(
    (comment) =>
      isBlockingReviewFeedback(comment) &&
      comment?.thread_status === "addressed",
  ).length;
  const resolvedFeedbackCount = decisionReviewComments.filter(
    (comment) =>
      isBlockingReviewFeedback(comment) &&
      comment?.thread_status === "resolved",
  ).length;
  const commentBadgeCount = activeDiscussionCount + openBlockingFeedbackCount;
  const footerProgress = resolveAnnotationFooterProgress({
    progress: detail?.progress,
    isReviewMode: isReviewWorkspaceMode,
    hasPrev: canNavigatePrev,
    hasNext: canNavigateNext,
  });

  const handleFocusCommentScope = useCallback(
    ({ labelId, targetAnnotatorId } = {}) => {
      const nextScope = commentScopeKey(labelId, targetAnnotatorId);
      setFocusedCommentScope(nextScope);

      const selector = targetAnnotatorId
        ? `[data-review-score-key="${labelId}:${targetAnnotatorId}"]`
        : labelId
          ? `[data-review-label-id="${labelId}"]`
          : '[data-review-item-summary="true"]';

      const scrollToScope = () => {
        const target = document.querySelector(selector);
        if (typeof target?.scrollIntoView === "function") {
          target.scrollIntoView({ block: "center", behavior: "smooth" });
        }
      };
      if (typeof window.requestAnimationFrame === "function") {
        window.requestAnimationFrame(scrollToScope);
      } else {
        window.setTimeout(scrollToScope, 0);
      }

      window.clearTimeout(focusTimeoutRef.current);
      focusTimeoutRef.current = window.setTimeout(
        () => setFocusedCommentScope(null),
        2400,
      );
    },
    [],
  );

  if (queueError && (!queueDetail || isQueueUnavailable(queueError))) {
    return <QueueLoadError error={queueError} onRetry={refetchQueueDetail} />;
  }

  // Loading state
  if (
    isInitialItemLoading ||
    !queueDetail ||
    isWaitingForAnnotatorSelection ||
    isInitialDetailLoading
  ) {
    return <LoadingScreen sx={{ height: "80vh" }} />;
  }

  // Reservation conflict
  if (isReservationConflict) {
    const msg =
      detailError?.detail ||
      detailError?.response?.data?.detail ||
      "This item is currently reserved by another annotator.";
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          height: "80vh",
          gap: 2,
        }}
      >
        <Iconify icon="solar:lock-linear" width={64} color="warning.main" />
        <Typography variant="h5">Item Reserved</Typography>
        <Alert severity="warning" sx={{ maxWidth: 480 }}>
          {msg}
        </Alert>
        <Button
          variant="outlined"
          onClick={handleNext}
          disabled={isFetchingNext}
        >
          Skip to Next Item
        </Button>
        <Button onClick={handleBack}>Back to Queue</Button>
      </Box>
    );
  }

  const detailErrorStatus =
    detailError?.statusCode ?? detailError?.response?.status;
  const hasTransientRefetchError =
    !!detailError &&
    detail?.item?.id === currentItemId &&
    (detailErrorStatus == null ||
      detailErrorStatus === 429 ||
      detailErrorStatus >= 500);

  if (detailError && !hasTransientRefetchError) {
    return (
      <AnnotateItemError
        statusCode={detailErrorStatus}
        onBack={handleBack}
        onRetry={refetchAnnotateDetail}
      />
    );
  }

  // Queue not active — block annotation
  const queueStatus = effectiveQueueStatus;
  const completedToggleDisabled =
    isChangingCompletedVisibility ||
    isQueueDetailFetching ||
    detailFetching ||
    !detail ||
    !canUseCompletedControls ||
    isAssignedToOther ||
    isAnnotateLockedForReview ||
    isAnnotatorSwitchPending;
  const canResumeCompletedSkipped =
    queueStatus === "completed" && detail?.item?.status === "skipped";
  const canEditCompletedItem =
    queueStatus === "completed" && detail?.item?.status === "completed";
  const canViewCompletedSubmissions =
    queueStatus === "completed" &&
    (isReviewWorkspaceMode || includeCompletedItems);
  if (
    queueStatus &&
    queueStatus !== "active" &&
    !canResumeCompletedSkipped &&
    !canEditCompletedItem &&
    !canViewCompletedSubmissions
  ) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          height: "80vh",
          gap: 2,
        }}
      >
        <Iconify icon="solar:lock-linear" width={64} color="warning.main" />
        <Typography variant="h5">Queue Not Active</Typography>
        <Typography color="text.secondary">
          This queue is currently <strong>{queueStatus}</strong>. Annotations
          can only be submitted when the queue is active.
        </Typography>
        <Button variant="outlined" color="primary" onClick={handleBack}>
          Back to Queue
        </Button>
      </Box>
    );
  }

  // No items / all done
  if (!currentItemId && !isInitialItemLoading) {
    const userProgress = progress?.user_progress;
    const hasUserProgress = userProgress && userProgress.total > 0;
    const skippedCount = hasUserProgress
      ? userProgress.skipped ?? 0
      : progress?.skipped ?? 0;
    const completedCount = hasUserProgress
      ? userProgress.completed ?? 0
      : progress?.completed ?? 0;
    const totalCount = hasUserProgress
      ? userProgress.total ?? 0
      : progress?.total ?? 0;

    return (
      <EmptyState
        icon="solar:check-circle-linear"
        title="All done"
        description={
          <>
            {isReviewWorkspaceMode
              ? "No items are waiting for review."
              : completedCount > 0 &&
                `${completedCount} of ${totalCount} items completed.`}
            {!isReviewWorkspaceMode &&
              completedCount === 0 &&
              "No more pending items in this queue."}
            {skippedCount > 0 &&
              ` You have ${skippedCount} skipped ${
                skippedCount === 1 ? "item" : "items"
              }. You can review them from the queue items list.`}
          </>
        }
        action={
          <Button
            variant="contained"
            color="primary"
            size="small"
            onClick={handleBack}
          >
            Back to queue
          </Button>
        }
        sx={{ minHeight: "80vh" }}
      />
    );
  }

  return (
    <Box
      data-testid="annotation-workspace-root"
      sx={{
        display: "flex",
        flexDirection: "column",
        // Fill the dashboard ``Main`` container exactly. ``Main`` is
        // already ``height: 100vh`` with no header above it inside this
        // route, so subtracting 64px (the old top-header offset) leaves a
        // dead band at the bottom — that's the whitespace below the
        // pagination row.
        height: "100%",
        minHeight: 0,
      }}
    >
      {hasTransientRefetchError && (
        <Alert
          severity="warning"
          action={
            <Button
              color="inherit"
              size="small"
              disabled={detailFetching}
              onClick={() => refetchAnnotateDetail()}
            >
              Try Again
            </Button>
          }
        >
          Could not refresh this item. Your unsaved changes are still here.
        </Alert>
      )}
      <AnnotateHeader
        queueName={detail?.queue?.name}
        progress={detail?.progress}
        onBack={handleBack}
        onSkip={handleSkip}
        isSkipping={isSkipping}
        isReviewMode={isReviewWorkspaceMode}
        isAssignedToOther={isAssignedToOther}
        isSkipDisabled={isSkipBlocked}
        showCompletedToggle={canUseCompletedControls}
        includeCompleted={includeCompletedItems}
        onIncludeCompletedChange={handleIncludeCompletedChange}
        completedToggleDisabled={completedToggleDisabled}
        isItemCompleted={isCurrentItemCompleted}
        completedByCurrentUser={completedByCurrentUser}
        onOpenComments={() => setCommentsOpen(true)}
        commentsDisabled={!currentItemId || !detail || !canDiscuss}
        commentBadgeCount={commentBadgeCount}
        activeCommentCount={activeDiscussionCount}
        openFeedbackCount={openBlockingFeedbackCount}
        addressedFeedbackCount={addressedFeedbackCount}
        resolvedFeedbackCount={resolvedFeedbackCount}
      />

      <ResizableSplit
        storageKey={
          isPairwiseItem
            ? "annotate-workspace-split:pairwise"
            : isReviewWorkspaceMode
              ? "annotate-workspace-split:review"
              : "annotate-workspace-split:annotate"
        }
        // The two sources of a pair need the width, the votes on it do not.
        initialRightWidth={
          isPairwiseItem ? 360 : isReviewWorkspaceMode ? 620 : 400
        }
        minLeftWidth={420}
        minRightWidth={isReviewWorkspaceMode && !isPairwiseItem ? 440 : 320}
        maxRightWidth={isReviewWorkspaceMode ? 820 : 560}
        rightBackground={
          isReviewWorkspaceMode ? "background.default" : "background.paper"
        }
        left={<ContentPanel item={detail?.item} />}
        right={
          <Box
            sx={{
              height: "100%",
              minHeight: 0,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {canReview && canAnnotate && (
              <Box sx={{ p: 1.5, pb: 0 }}>
                <Typography
                  variant="caption"
                  fontWeight={600}
                  color="text.secondary"
                  sx={{ display: "block", mb: 0.75 }}
                >
                  Workspace action
                </Typography>
                <ToggleButtonGroup
                  exclusive
                  fullWidth
                  size="small"
                  value={workspaceMode}
                  onChange={handleWorkspaceModeChange}
                  aria-label="annotation workspace mode"
                >
                  <ToggleButton value={WORKSPACE_MODES.ANNOTATE}>
                    Annotate my answers
                  </ToggleButton>
                  <ToggleButton value={WORKSPACE_MODES.REVIEW}>
                    {requiresReview ? "Review submissions" : "View submissions"}
                  </ToggleButton>
                </ToggleButtonGroup>
              </Box>
            )}
            {!isReviewWorkspaceMode && isManualAssignment && detail?.item && (
              <ItemAssignmentPanel
                item={detail.item}
                annotators={queueAnnotators}
                currentUserId={currentUserId}
                canAnnotate={canAnnotate}
                canManageAssignments={canManageAssignments}
                onAssign={handleAssignCurrentItem}
                isPending={isAssigningItem}
              />
            )}
            <Box
              data-testid="annotation-workspace-side-panel-body"
              sx={{
                flex: 1,
                minHeight: 0,
                display: "flex",
                flexDirection: "column",
              }}
            >
              {isReviewWorkspaceMode ? (
                <>
                  {requiresReview && !isPendingReview && (
                    <Alert severity="info" sx={{ m: 1.5, mb: 0 }}>
                      This item is not waiting for review. Review actions appear
                      on items submitted for review.
                    </Alert>
                  )}
                  {hasOwnSubmittedReviewAnnotation && (
                    <Alert severity="info" sx={{ m: 1.5, mb: 0 }}>
                      You submitted annotations for this item, so review actions
                      are unavailable.
                    </Alert>
                  )}
                  <Box sx={{ flex: 1, minHeight: 0 }}>
                    {isPairwiseItem ? (
                      <PairwiseReviewPanel
                        key={detail.item.id}
                        votes={submissions}
                        reviewNotes={detail.item.review_notes || ""}
                        showReviewActions={showReviewActions}
                        isPending={isReviewing || isShownItemStale}
                        onApprove={handleApprove}
                        onReject={handleReject}
                        onDirtyChange={handleDirtyChange}
                      />
                    ) : (
                      <AnnotationComparisonPanel
                        item={detail?.item}
                        annotations={shownAnnotations}
                        labels={detail?.labels || []}
                        spanNotes={detail?.span_notes || []}
                        annotators={queueAnnotators}
                        currentUserId={currentUserId}
                        viewingAnnotatorId={viewingAnnotatorId}
                        onViewingAnnotatorChange={handleViewingAnnotatorChange}
                        onApprove={handleApprove}
                        onReject={handleReject}
                        onDirtyChange={handleDirtyChange}
                        isPending={isReviewing}
                        reviewStatus={detail?.item?.review_status}
                        reviewNotes={detail?.item?.review_notes || ""}
                        reviewComments={reviewComments}
                        queueId={queueId}
                        itemId={currentItemId}
                        showReviewActions={showReviewActions}
                        focusedCommentScope={focusedCommentScope}
                      />
                    )}
                  </Box>
                </>
              ) : isBlockedAssignedToOther ? (
                <Stack
                  alignItems="center"
                  justifyContent="center"
                  spacing={2}
                  sx={{ flex: 1, minHeight: 0, p: 3, textAlign: "center" }}
                >
                  <Iconify
                    icon="solar:lock-linear"
                    width={43}
                    color="text.disabled"
                  />
                  <Typography variant="subtitle1" color="text.secondary">
                    Assigned to {assignedToName || "another annotator"}
                  </Typography>
                  <Typography variant="body2" color="text.disabled">
                    This item is assigned to someone else. You cannot annotate
                    it.
                  </Typography>
                  <Button
                    variant="outlined"
                    color="primary"
                    size="small"
                    onClick={handleNext}
                    disabled={isFetchingNext}
                  >
                    Skip to Next Item
                  </Button>
                </Stack>
              ) : isPairwiseItem ? (
                <Box sx={{ flex: 1, minHeight: 0 }}>
                  {isViewingOtherAnnotator ? (
                    <PairwiseReviewPanel
                      key={detail.item.id}
                      votes={submissions}
                      reviewNotes={detail.item.review_notes || ""}
                      onApprove={handleApprove}
                      onReject={handleReject}
                    />
                  ) : (
                    <PairwiseVotePanel
                      key={detail.item.id}
                      vote={submissions.find((vote) =>
                        annotationBelongsToCurrentUser(vote, currentUserId),
                      )}
                      instructions={detail?.queue?.instructions}
                      reviewFeedback={
                        detail.item.review_status === "rejected"
                          ? detail.item.review_notes || ""
                          : ""
                      }
                      onSubmit={handleVote}
                      onDirtyChange={handleDirtyChange}
                      isPending={isVoting || isShownItemStale}
                      // The server says when it would refuse a vote, for
                      // example when the pair has all its votes.
                      readOnly={
                        labelPanelReadOnly ||
                        Boolean(detail.pairwise_vote_refusal)
                      }
                      readOnlyReason={
                        labelPanelReadOnlyReason || detail.pairwise_vote_refusal
                      }
                    />
                  )}
                </Box>
              ) : isViewingAllAnnotators ? (
                <Box sx={{ flex: 1, minHeight: 0 }}>
                  <AnnotationComparisonPanel
                    item={detail?.item}
                    labels={detail?.labels || []}
                    annotations={shownAnnotations}
                    spanNotes={detail?.span_notes || []}
                    annotators={queueAnnotators}
                    currentUserId={currentUserId}
                    viewingAnnotatorId={viewingAnnotatorId}
                    onViewingAnnotatorChange={handleViewingAnnotatorChange}
                    onDirtyChange={handleDirtyChange}
                    reviewStatus={detail?.item?.review_status}
                    reviewNotes={detail?.item?.review_notes || ""}
                    reviewComments={reviewComments}
                    queueId={queueId}
                    itemId={currentItemId}
                    focusedCommentScope={focusedCommentScope}
                  />
                </Box>
              ) : (
                <Box sx={{ flex: 1, minHeight: 0 }}>
                  <LabelPanel
                    ref={labelPanelRef}
                    labels={detail?.labels || []}
                    annotations={shownAnnotations}
                    sidesSwapped={swapped}
                    initialItemNotes={detail?.existing_notes || ""}
                    reviewFeedback={detail?.item?.review_notes || ""}
                    reviewComments={detail?.review_comments || []}
                    instructions={detail?.queue?.instructions}
                    onSubmit={handleSubmitAndNext}
                    isPending={isSubmitting || isCompleting}
                    queueId={queueId}
                    itemId={currentItemId}
                    detailItemId={detail?.item?.id}
                    onDirtyChange={handleDirtyChange}
                    readOnly={labelPanelReadOnly}
                    readOnlyReason={labelPanelReadOnlyReason}
                    annotators={null}
                    viewingAnnotatorId={viewingAnnotatorId}
                    currentUserId={currentUserId}
                    isAnnotatorSwitchPending={isAnnotatorSwitchPending}
                    onViewingAnnotatorChange={handleViewingAnnotatorChange}
                    focusedCommentScope={focusedCommentScope}
                    submitLabel={
                      isCurrentItemCompleted
                        ? "Update & Next"
                        : requiresReview
                          ? "Submit for Review"
                          : "Submit & Next"
                    }
                  />
                </Box>
              )}
            </Box>
          </Box>
        }
      />

      {/* Pagination is available in every workspace mode — reviewers
          and view-submissions readers need to navigate items the same
          way annotators do. */}
      <AnnotateFooter
        currentPosition={footerProgress.currentPosition}
        total={footerProgress.total}
        onPrev={handlePrev}
        onNext={handleNext}
        hasPrev={canNavigatePrev}
        hasNext={canNavigateNext}
        isLoadingPrev={isLoadingPrevNav}
        isLoadingNext={isLoadingNextNav}
      />

      <CollaborationDrawer
        open={commentsOpen}
        onClose={() => setCommentsOpen(false)}
        queueId={queueId}
        itemId={currentItemId}
        itemLabel={itemContextLabel(detail?.item, currentItemId)}
        labels={detail?.labels || []}
        members={queueMembers}
        comments={reviewComments}
        threads={reviewThreads}
        canTargetMembers={canReview}
        canComment={canDiscuss}
        onFocusScope={handleFocusCommentScope}
      />
    </Box>
  );
}
