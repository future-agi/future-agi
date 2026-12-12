import { ENV_STATUS, READING_SOURCES_STAGE, SOURCE_NEEDS_REPAIR_STAGE, SOURCE_READ_FAILED_STAGE } from "../../myEnvironments.constants";
import { WORKSPACE_COPY } from "../workspace.constants";
import {
  checkableRuleIds,
  sourceDiagnosticMessage,
} from "../sources/importSourceReview";
import {
  REVIEW_COPY,
  REVIEW_STATUS,
  SOURCE_LABEL,
} from "./designReview.constants";

export const sourceLabel = (source) => SOURCE_LABEL[source] || null;

export function commonSource(sources) {
  const counts = new Map();
  sources
    .filter(Boolean)
    .forEach((one) => counts.set(one, (counts.get(one) || 0) + 1));
  return [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] || null;
}

export function tableUsage(tables, tools) {
  const names = new Set(tables.map((table) => table.name));
  const byTable = new Map(
    tables.map((table) => [table.name, { changes: [], reads: [] }]),
  );
  const none = [];
  tools.forEach((tool) => {
    const changed = (tool.tables_changed || []).filter((name) =>
      names.has(name),
    );
    const read = (tool.tables_read || []).filter(
      (name) => names.has(name) && !changed.includes(name),
    );
    changed.forEach((name) => byTable.get(name).changes.push(tool));
    read.forEach((name) => byTable.get(name).reads.push(tool));
    if (!changed.length && !read.length) none.push(tool);
  });
  return { byTable, none };
}

export const plannedScenarios = (useCases) =>
  useCases.reduce((total, one) => total + (one.planned_scenarios || 0), 0);

export function isParked(createdAt, now, continuedAt, parkAfter) {
  const since = Math.max(
    createdAt ? Date.parse(createdAt) || 0 : 0,
    continuedAt || 0,
  );
  return since > 0 && now - since >= parkAfter;
}

export const kept = (items) => (items || []).filter((item) => !item.removed);

const COLLECTIONS = {
  table: ["tables", "name"],
  tool: ["tools", "name"],
  rule: ["rules", "text"],
  use_case: ["use_cases", "text"],
};

export function removedItems(review) {
  return (review.edits || [])
    .filter((edit) => edit.op === "remove" && COLLECTIONS[edit.kind])
    .map((edit) => {
      const [collection, labelKey] = COLLECTIONS[edit.kind];
      const item = (review[collection] || []).find((one) => one.id === edit.id);
      return (
        item && {
          editId: edit.edit_id,
          kind: edit.kind,
          id: edit.id,
          label: item[labelKey],
        }
      );
    })
    .filter(Boolean);
}

export const REPAIRABLE_DIAGNOSTIC_CODES = new Set([
  "source_privacy_unresolved",
  "source_schema_ambiguous",
  "source_schema_needs_repair",
]);

export const isFailureDiagnostic = (diagnostic) =>
  diagnostic?.severity === "blocking" &&
  Boolean(diagnostic?.code) &&
  !REPAIRABLE_DIAGNOSTIC_CODES.has(diagnostic.code);

export const failureDiagnosticKey = (diagnostic) =>
  `${diagnostic?.code || ""}\0${diagnostic?.span?.source_id || ""}\0${sourceDiagnosticMessage(diagnostic)}`;

const SOURCE_STATUS = {
  reading: "reading",
  accepting: "adding",
  accepted: "added",
};

function itemSourceId(item) {
  const [kind, first] = (item?.key || "").split(":");
  return kind === "document" && first
    ? `src_${first.replaceAll("-", "")}`
    : null;
}

function readFrom(item, source) {
  const origin = source.origin || {};
  const [kind, first, second] = item.key.split(":");
  if (kind === "document")
    return (
      origin.document_id === first ||
      source.pin?.source_id === `src_${first.replaceAll("-", "")}`
    );
  if (kind !== "kb" || origin.kind !== "knowledge_base") return false;
  return origin.kb_id === first && (!second || origin.file_id === second);
}

export const nothingPrepared = (review) =>
  review?.state === "needs_repair" && !review?.draft_digest;

export const sourcesFailed = (review) => {
  if (review?.state !== "needs_repair") return false;
  const diagnostics = review.preview?.diagnostics || [];
  if (diagnostics.some(isFailureDiagnostic)) return true;
  const hasRepairable = diagnostics.some(
    (one) =>
      one.severity === "blocking" && REPAIRABLE_DIAGNOSTIC_CODES.has(one.code),
  );
  return !review.draft_digest && !hasRepairable;
};

export const canRetrySources = (review) =>
  nothingPrepared(review) || sourcesFailed(review);

export function sourceRows(items = [], review, loadFailed = false) {
  const state = review?.state;
  const sources = review?.preview?.sources || [];
  const failures = (review?.preview?.diagnostics || []).filter(
    isFailureDiagnostic,
  );
  const general = failures.find((one) => !one.span?.source_id) || null;
  const reviewFailed = sourcesFailed(review);
  return items.map((item) => {
    const found = sources.filter((source) => readFrom(item, source));
    const expectedId = itemSourceId(item);
    const own =
      failures.find(
        (one) =>
          (expectedId && one.span?.source_id === expectedId) ||
          found.some((source) => source.pin?.source_id === one.span?.source_id),
      ) || null;
    const fallbackFailure =
      !found.length && reviewFailed
        ? general ||
          (failures.length === 1 && items.length === 1 ? failures[0] : null) ||
          (!failures.length
            ? { code: "source_processor_unavailable", severity: "blocking", span: {} }
            : null)
        : null;
    const failure =
      state === "needs_repair" ? own || fallbackFailure : null;
    const status = !review
      ? loadFailed
        ? "unavailable"
        : "reading"
      : SOURCE_STATUS[state] || (failure ? "failed" : "read");
    return {
      ...item,
      purpose: item.purpose || found[0]?.pin?.role || null,
      status,
      found,
      failure,
      failureReason: failure ? sourceDiagnosticMessage(failure) : "",
    };
  });
}

export function approveBlockedBy({ sourceReview, acceptable, loadFailed }) {
  if (!sourceReview && loadFailed) return "sourcesUnavailable";
  if (!sourceReview || sourceReview.state === "reading")
    return "readingSources";
  if (sourceReview.state === "accepting") return "addingSources";
  if (sourcesFailed(sourceReview)) return "sourceFailed";
  if (!acceptable?.ready || !acceptable?.body) return "sourceChoices";
  return null;
}

export function hasPolicySources(items = [], sourceReview = null) {
  if (items.some((item) => item?.purpose === "policy")) return true;
  return (sourceReview?.preview?.sources || []).some(
    (source) => source?.pin?.role === "policy",
  );
}

/**
 * Single source of truth for the Design Review screen: header badge, Approve &
 * build button, BuilderConsole message, Run blocked tooltip, and summary count
 * all derive from this one pure function so "Awaiting approval" can never
 * appear while Approve & build is disabled.
 */
export function resolveDesignReviewState({
  review = null,
  reviewLoading = false,
  reviewError = false,
  sources = null,
  sourceReview = null,
  sourceLoadFailed = false,
  acceptable = null,
  parked = false,
  editingOpen = false,
  canEdit = true,
  busy = false,
} = {}) {
  const hasSources = Boolean(sources);
  const sourcesBlock = hasSources
    ? approveBlockedBy({
        sourceReview,
        acceptable,
        loadFailed: sourceLoadFailed,
      })
    : null;
  const hasPolicy = hasSources
    ? hasPolicySources(sources.items, sourceReview)
    : false;
  const previewPolicyRules = hasSources
    ? checkableRuleIds(sourceReview?.preview).length
    : 0;
  const policyRuleCount =
    hasSources && acceptable?.policyRuleCount != null
      ? acceptable.policyRuleCount
      : previewPolicyRules;

  const sourceSummaryState = !hasSources
    ? null
    : sourcesBlock === "readingSources"
      ? "reading"
      : sourcesBlock === "sourceFailed"
        ? "failed"
        : sourcesBlock === "sourcesUnavailable"
          ? "unavailable"
          : sourcesBlock === "sourceChoices"
            ? "choices"
            : sourcesBlock === "addingSources"
              ? "adding"
              : "ready";
  const sourceSummary = hasSources
    ? {
        state: sourceSummaryState,
        hasPolicy,
        policyRules: policyRuleCount,
      }
    : null;

  if (reviewLoading) {
    const readingSources = hasSources && sourcesBlock === "readingSources";
    return {
      waiting: false,
      retryAccept: false,
      addingSources: false,
      emptyWorld: false,
      sourcesBlock,
      sourceSummary,
      canApprove: false,
      approveDisabled: true,
      approveTip: "",
      headerStatus: readingSources
        ? ENV_STATUS.READING_SOURCES
        : ENV_STATUS.READING,
      headerLabel: readingSources
        ? WORKSPACE_COPY.readingSourcesLabel
        : REVIEW_COPY.headerLabels.loading,
      headerTooltip: readingSources
        ? WORKSPACE_COPY.readingSourcesTooltip
        : REVIEW_COPY.chatByState.loading,
      chatBlockedMessage: readingSources
        ? REVIEW_COPY.chatByState.readingSources
        : REVIEW_COPY.chatByState.loading,
      runBlockedReason: readingSources
        ? REVIEW_COPY.runBlockedByState.readingSources
        : REVIEW_COPY.runBlockedByState.loading,
    };
  }

  if (reviewError || !review) {
    return {
      waiting: false,
      retryAccept: false,
      addingSources: false,
      emptyWorld: false,
      sourcesBlock,
      sourceSummary,
      canApprove: false,
      approveDisabled: true,
      approveTip: "",
      headerStatus: ENV_STATUS.NEEDS_CHANGES,
      headerLabel: REVIEW_COPY.headerLabels.loadError,
      headerTooltip: REVIEW_COPY.chatByState.loadError,
      chatBlockedMessage: REVIEW_COPY.chatByState.loadError,
      runBlockedReason: REVIEW_COPY.runBlockedByState.loadError,
    };
  }

  const waiting = review.status === REVIEW_STATUS.AWAITING;
  const retryAccept =
    hasSources &&
    review.status === REVIEW_STATUS.APPROVED &&
    sourceReview?.state === "ready" &&
    Boolean(sourceReview?.acceptance_error);
  const addingSources =
    hasSources &&
    review.status === REVIEW_STATUS.APPROVED &&
    sourceReview?.state !== "accepted" &&
    !retryAccept;

  const tables = kept(review.tables);
  const tools = kept(review.tools);
  const rules = kept(review.rules);
  const useCases = kept(review.use_cases);
  const emptyWorld =
    !tables.length && !tools.length && !rules.length && !useCases.length;

  const reviewOpen = waiting || retryAccept;
  const canApprove =
    reviewOpen &&
    !parked &&
    !review.agent_changed &&
    !emptyWorld &&
    !sourcesBlock;
  const approveDisabled = !canApprove || !canEdit || busy || editingOpen;

  const approveTip = review.agent_changed
    ? REVIEW_COPY.agentChanged
    : emptyWorld
      ? REVIEW_COPY.emptyWorldTip
      : editingOpen
        ? REVIEW_COPY.finishEditing
        : sourcesBlock
          ? REVIEW_COPY.approveBlocked[sourcesBlock]
          : "";

  let headerStatus = ENV_STATUS.AWAITING_APPROVAL;
  let headerLabel = null;
  let headerTooltip = WORKSPACE_COPY.awaitingApprovalTooltip;
  let chatBlockedMessage = REVIEW_COPY.chatBlocked;
  let runBlockedReason = REVIEW_COPY.runBlocked;

  if (addingSources) {
    headerStatus = ENV_STATUS.ADDING_SOURCES;
    headerTooltip = WORKSPACE_COPY.addingSourcesTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.addingSources;
    runBlockedReason = REVIEW_COPY.runBlockedByState.addingSources;
  } else if (review.status === REVIEW_STATUS.APPROVED && !retryAccept) {
    headerStatus = ENV_STATUS.BUILDING;
    headerTooltip = WORKSPACE_COPY.buildingTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.approved;
    runBlockedReason = REVIEW_COPY.runBlockedByState.approved;
  } else if (review.status === REVIEW_STATUS.DISCARDED) {
    headerStatus = ENV_STATUS.CANCELLED;
    headerTooltip = REVIEW_COPY.discarded;
    chatBlockedMessage = REVIEW_COPY.chatByState.discarded;
    runBlockedReason = REVIEW_COPY.runBlockedByState.discarded;
  } else if (!reviewOpen) {
    headerStatus = ENV_STATUS.NEEDS_CHANGES;
    headerLabel = REVIEW_COPY.headerLabels.unavailable;
    headerTooltip = REVIEW_COPY.chatByState.unavailable;
    chatBlockedMessage = REVIEW_COPY.chatByState.unavailable;
    runBlockedReason = REVIEW_COPY.runBlockedByState.unavailable;
  } else if (parked) {
    headerStatus = ENV_STATUS.PARKED;
    headerTooltip = WORKSPACE_COPY.parkedTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.parked;
    runBlockedReason = REVIEW_COPY.runBlockedByState.parked;
  } else if (review.agent_changed) {
    headerStatus = ENV_STATUS.NEEDS_CHANGES;
    headerTooltip = REVIEW_COPY.agentChanged;
    chatBlockedMessage = REVIEW_COPY.chatByState.agentChanged;
    runBlockedReason = REVIEW_COPY.runBlockedByState.agentChanged;
  } else if (emptyWorld) {
    headerStatus = ENV_STATUS.NEEDS_CHANGES;
    headerTooltip = REVIEW_COPY.emptyWorldTip;
    chatBlockedMessage = REVIEW_COPY.chatByState.emptyWorld;
    runBlockedReason = REVIEW_COPY.runBlockedByState.emptyWorld;
  } else if (sourcesBlock === "readingSources") {
    headerStatus = ENV_STATUS.READING_SOURCES;
    headerTooltip = WORKSPACE_COPY.readingSourcesTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.readingSources;
    runBlockedReason = REVIEW_COPY.runBlockedByState.readingSources;
  } else if (sourcesBlock === "addingSources") {
    headerStatus = ENV_STATUS.ADDING_SOURCES;
    headerTooltip = WORKSPACE_COPY.addingSourcesTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.addingSources;
    runBlockedReason = REVIEW_COPY.runBlockedByState.addingSources;
  } else if (sourcesBlock === "sourceFailed") {
    headerStatus = ENV_STATUS.SOURCE_FAILED;
    headerTooltip = WORKSPACE_COPY.sourceFailedTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.sourceFailed;
    runBlockedReason = REVIEW_COPY.runBlockedByState.sourceFailed;
  } else if (sourcesBlock === "sourcesUnavailable") {
    headerStatus = ENV_STATUS.SOURCE_FAILED;
    headerTooltip = REVIEW_COPY.approveBlocked.sourcesUnavailable;
    chatBlockedMessage = REVIEW_COPY.chatByState.sourcesUnavailable;
    runBlockedReason = REVIEW_COPY.runBlockedByState.sourcesUnavailable;
  } else if (sourcesBlock === "sourceChoices") {
    headerStatus = ENV_STATUS.NEEDS_REVIEW;
    headerTooltip = WORKSPACE_COPY.needsReviewTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.sourceChoices;
    runBlockedReason = REVIEW_COPY.runBlockedByState.sourceChoices;
  } else if (editingOpen) {
    headerStatus = ENV_STATUS.NEEDS_REVIEW;
    headerLabel = REVIEW_COPY.headerLabels.editingRule;
    headerTooltip = REVIEW_COPY.finishEditing;
    chatBlockedMessage = REVIEW_COPY.chatByState.editingRule;
    runBlockedReason = REVIEW_COPY.runBlockedByState.editingRule;
  }

  return {
    waiting,
    retryAccept,
    addingSources,
    emptyWorld,
    sourcesBlock,
    sourceSummary,
    canApprove: canApprove && !editingOpen,
    approveDisabled,
    approveTip,
    headerStatus,
    headerLabel,
    headerTooltip,
    chatBlockedMessage,
    runBlockedReason,
  };
}

/**
 * Single source of truth for standalone source-review flows (non-design-review
 * agent builds, scratch/template designs, and copy customization).
 */
export function resolveSourceReviewState({
  sourceReview = null,
  sourceLoadFailed = false,
  jobSourceReview = null,
  jobStage = null,
  panelState = null,
} = {}) {
  const state = sourceReview?.state || jobSourceReview?.state || null;
  const chat = REVIEW_COPY.sourceReviewChat;

  if (sourceLoadFailed) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.SOURCE_FAILED,
      headerTooltip: WORKSPACE_COPY.sourceFailedTooltip,
      chatEmptyMessage: chat.failed.empty,
      chatFrozenReason: chat.failed.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourceFailed,
    };
  }
  if (
    state === "reading" ||
    (!sourceReview && jobStage === READING_SOURCES_STAGE)
  ) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.READING_SOURCES,
      headerTooltip: WORKSPACE_COPY.readingSourcesTooltip,
      chatEmptyMessage: chat.reading.empty,
      chatFrozenReason: chat.reading.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.readingSources,
    };
  }
  if (state === "accepting" || panelState?.accepting) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.ADDING_SOURCES,
      headerTooltip: WORKSPACE_COPY.addingSourcesTooltip,
      chatEmptyMessage: chat.adding.empty,
      chatFrozenReason: chat.adding.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.addingSources,
    };
  }
  if (
    sourcesFailed(sourceReview) ||
    (!sourceReview &&
      (jobSourceReview?.failed || jobStage === SOURCE_READ_FAILED_STAGE))
  ) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.SOURCE_FAILED,
      headerTooltip: WORKSPACE_COPY.sourceFailedTooltip,
      chatEmptyMessage: chat.failed.empty,
      chatFrozenReason: chat.failed.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourceFailed,
    };
  }
  if (
    state === "needs_repair" ||
    (!sourceReview && jobStage === SOURCE_NEEDS_REPAIR_STAGE)
  ) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.NEEDS_REVIEW,
      headerTooltip: WORKSPACE_COPY.needsReviewTooltip,
      chatEmptyMessage: chat.needsRepair.empty,
      chatFrozenReason: chat.needsRepair.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourceChoices,
    };
  }
  if (state === "cancelled") {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.CANCELLED,
      headerTooltip: chat.cancelled.empty,
      chatEmptyMessage: chat.cancelled.empty,
      chatFrozenReason: chat.cancelled.frozen,
      runBlockedReason: chat.cancelled.empty,
    };
  }
  if (state === "expired") {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.NEEDS_CHANGES,
      headerTooltip: chat.expired.empty,
      chatEmptyMessage: chat.expired.empty,
      chatFrozenReason: chat.expired.frozen,
      runBlockedReason: chat.expired.empty,
    };
  }
  if (state === "ready") {
    const readyToApprove =
      panelState != null
        ? Boolean(panelState.canAccept) &&
          !panelState.pending &&
          !panelState.stale
        : sourceReview != null
          ? Boolean(
              sourceReview.draft_digest && sourceReview.scope?.schema_digest,
            )
          : false;
    if (readyToApprove) {
      return {
        canApprove: true,
        headerStatus: ENV_STATUS.AWAITING_APPROVAL,
        headerTooltip: "Review and approve sources to continue.",
        chatEmptyMessage: chat.ready.empty,
        chatFrozenReason: chat.ready.frozen,
        runBlockedReason: REVIEW_COPY.runBlocked,
      };
    }
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.NEEDS_REVIEW,
      headerTooltip: WORKSPACE_COPY.needsReviewTooltip,
      chatEmptyMessage: chat.needsRepair.empty,
      chatFrozenReason: chat.needsRepair.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourceChoices,
    };
  }
  return {
    canApprove: false,
    headerStatus: ENV_STATUS.READING_SOURCES,
    headerTooltip: WORKSPACE_COPY.readingSourcesTooltip,
    chatEmptyMessage: chat.reading.empty,
    chatFrozenReason: chat.reading.frozen,
    runBlockedReason: REVIEW_COPY.runBlockedByState.readingSources,
  };
}

export function withReviewHeaderStatus(env, reviewState) {
  if (!env || !reviewState) return env;
  const awaiting = reviewState.headerStatus === ENV_STATUS.AWAITING_APPROVAL;
  return {
    ...env,
    status: reviewState.headerStatus,
    awaitingApproval: awaiting,
    statusLabel: reviewState.headerLabel || undefined,
    statusTooltip: reviewState.headerTooltip || undefined,
    buildingLabel: awaiting ? WORKSPACE_COPY.awaitingApprovalLabel : undefined,
    buildingTooltip: reviewState.headerTooltip || undefined,
  };
}
