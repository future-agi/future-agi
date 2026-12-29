import { useCallback, useEffect, useRef, useState } from "react";
import { useDesignReview } from "src/api/simulate-environments/designReview";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import useSessionState from "../sources/useSessionState";
import { PARK_AFTER_MS, REVIEW_STATUS } from "./designReview.constants";
import { isParked, kept, resolveDesignReviewState } from "./designReview.utils";

function useMinuteClock(enabled) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!enabled) return undefined;
    const timer = setInterval(() => setNow(Date.now()), 30 * 1000);
    return () => clearInterval(timer);
  }, [enabled]);
  return now;
}

/**
 * @typedef {object} DesignReviewControllerOptions
 * @property {string} envId
 * @property {import("../shell/workspaceShell.types").ReviewedSources | null} [sources]
 * @property {import("../shell/workspaceShell.types").JobSourceReview | null} [jobSourceReview]
 * @property {string | null} [jobStage]
 * @property {boolean} [enabled]
 * @property {((state: string) => void) | null} [onSourceSettled]
 */

/**
 * Shared design-review controller read by both EnvironmentWorkspace (Header +
 * BuilderConsole) and DesignReviewStage (summary + Approve & build) so they
 * render from one synchronous state and can never disagree.
 *
 * @param {DesignReviewControllerOptions} options
 */
export default function useDesignReviewController({
  envId,
  sources = null,
  jobSourceReview = null,
  jobStage = null,
  enabled = true,
  onSourceSettled = null,
}) {
  const { canEdit } = useSimulationAccess();
  const reviewQuery = useDesignReview(envId, { enabled });
  const sourceQuery = useEnvironmentSourceReview(
    enabled ? sources?.reviewId : null,
  );
  const [reported, setAcceptable] = useState(null);
  const onAcceptable = useCallback((next) => setAcceptable(next), []);
  const acceptable =
    reported?.body && reported.body.review_id !== sources?.reviewId
      ? null
      : reported;

  const [applyingFrom, setApplyingFrom] = useSessionState(
    sources?.reviewId ? `source-review:${sources.reviewId}:applying` : null,
    null,
  );
  const sawReading = useRef(false);
  const sourceReview = sourceQuery.data;
  if (applyingFrom != null && sourceReview?.state === "reading") {
    sawReading.current = true;
  }
  const applyingSettled =
    applyingFrom != null &&
    Boolean(sourceReview) &&
    sourceReview.state !== "reading" &&
    (sawReading.current || sourceReview.revision > applyingFrom);
  useEffect(() => {
    if (applyingSettled) {
      sawReading.current = false;
      setApplyingFrom(null);
    }
  }, [applyingSettled, setApplyingFrom]);
  const onApplying = useCallback(
    (byButton, revision) => {
      if (!byButton) sawReading.current = false;
      setApplyingFrom(byButton ? revision : null);
    },
    [setApplyingFrom],
  );
  const applying = applyingFrom != null && !applyingSettled;
  const [mutatingSources, setMutatingSources] = useState(false);
  const onSourcesBusy = useCallback(
    (next) => setMutatingSources(Boolean(next)),
    [],
  );

  const [editingRule, setEditingRule] = useState(null);
  const [addingRule, setAddingRule] = useState(false);
  const [continuedAt, setContinuedAt] = useState(null);
  const onContinue = useCallback(() => setContinuedAt(Date.now()), []);
  const now = useMinuteClock(enabled);

  // Notify caller when a background source read/accept finishes so job and
  // environment-list caches refresh without a page reload.
  const sourceState = sourceQuery.data?.state;
  const previousSourceState = useRef(sourceState);
  useEffect(() => {
    const prev = previousSourceState.current;
    previousSourceState.current = sourceState;
    if (
      enabled &&
      prev &&
      sourceState &&
      sourceState !== prev &&
      (["reading", "accepting"].includes(prev) ||
        ["cancelled", "expired"].includes(sourceState))
    ) {
      onSourceSettled?.(sourceState);
    }
  }, [enabled, sourceState, onSourceSettled]);

  const review = reviewQuery.data;
  const waiting = review?.status === REVIEW_STATUS.AWAITING;
  const parked =
    waiting && isParked(review?.created_at, now, continuedAt, PARK_AFTER_MS);
  const rules = kept(review?.rules);
  const editingOpen =
    canEdit &&
    waiting &&
    (addingRule || rules.some((rule) => rule.id === editingRule));

  const state = resolveDesignReviewState({
    review,
    reviewLoading: reviewQuery.isLoading,
    reviewError: reviewQuery.isError,
    sources,
    sourceReview,
    sourceLoadFailed: sourceQuery.isError,
    applyingSources: applying,
    mutatingSources,
    jobSourceReview,
    jobStage,
    acceptable,
    parked,
    editingOpen,
    canEdit,
  });

  return {
    canEdit,
    review,
    isLoading: reviewQuery.isLoading,
    isError: reviewQuery.isError,
    refetch: reviewQuery.refetch,
    sourceReview,
    sourceLoadFailed: sourceQuery.isError,
    acceptable,
    onAcceptable,
    applying,
    onApplying,
    onSourcesBusy,
    editingRule,
    setEditingRule,
    addingRule,
    setAddingRule,
    editingOpen,
    continuedAt,
    onContinue,
    parked,
    state,
  };
}
