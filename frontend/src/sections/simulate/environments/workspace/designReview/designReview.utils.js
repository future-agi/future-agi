import {
  APPLYING_SOURCES_STAGE,
  ENV_STATUS,
  READING_SOURCES_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
  SOURCE_READ_FAILED_STAGE,
} from "../../myEnvironments.constants";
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

// Blocking diagnostics the reviewer can resolve in the UI; any other blocking
// diagnostic on a needs_repair review is treated as a read failure.
export const REPAIRABLE_DIAGNOSTIC_CODES = new Set([
  "source_privacy_unresolved",
  "source_schema_ambiguous",
  "source_schema_needs_repair",
]);
export const RESOLVABLE_CODES = REPAIRABLE_DIAGNOSTIC_CODES;

export const isFailureDiagnostic = (diagnostic) =>
  diagnostic?.severity === "blocking" &&
  Boolean(diagnostic?.code) &&
  !REPAIRABLE_DIAGNOSTIC_CODES.has(diagnostic.code);

const isRepairableDiagnostic = (diagnostic) =>
  diagnostic?.severity === "blocking" &&
  REPAIRABLE_DIAGNOSTIC_CODES.has(diagnostic?.code);

export const failureDiagnosticKey = (diagnostic) =>
  `${diagnostic?.code || ""}\0${diagnostic?.span?.source_id || ""}\0${sourceDiagnosticMessage(diagnostic)}`;

const SOURCE_STATUS = {
  reading: "reading",
  accepting: "adding",
  accepted: "added",
  cancelled: "cancelled",
  expired: "expired",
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

export const canRetrySources = (review) => sourcesFailed(review);

export function sourceRows(items = [], review, loadFailed = false) {
  const state = review?.state;
  const sources = review?.preview?.sources || [];
  const diagnostics = review?.preview?.diagnostics || [];
  const failures = diagnostics.filter(isFailureDiagnostic);
  const repairs = diagnostics.filter(isRepairableDiagnostic);
  const repairChoiceIds = new Set(
    (review?.preview?.destination_schema?.repair_choices || [])
      .map((choice) => choice?.source_id)
      .filter(Boolean),
  );
  const general = failures.find((one) => !one.span?.source_id) || null;
  const reviewFailed = sourcesFailed(review);
  const matchedFailures = new Set();

  const preliminary = items.map((item) => {
    const found = sources.filter((source) => readFrom(item, source));
    const expectedId = itemSourceId(item);
    const own =
      failures.find(
        (one) =>
          (expectedId && one.span?.source_id === expectedId) ||
          found.some((source) => source.pin?.source_id === one.span?.source_id),
      ) || null;
    if (own) matchedFailures.add(own);
    return { item, found, expectedId, own };
  });

  const unmatchedFailures = failures.filter(
    (one) => one.span?.source_id && !matchedFailures.has(one),
  );
  const missingCount = preliminary.filter(
    (entry) => !entry.found.length && !entry.own,
  ).length;
  const hasGlobalSchemaAmbiguity = repairs.some(
    (one) => one.code === "source_schema_ambiguous" && !one.span?.source_id,
  );

  return preliminary.map(({ item, found, expectedId, own }) => {
    const fallbackFailure =
      !found.length && reviewFailed
        ? general ||
          (unmatchedFailures.length === 1 && missingCount === 1
            ? unmatchedFailures[0]
            : null) ||
          (!failures.length
            ? {
                code: "source_processor_unavailable",
                severity: "blocking",
                span: {},
              }
            : null)
        : null;
    const failure = state === "needs_repair" ? own || fallbackFailure : null;
    const needsRepair =
      state === "needs_repair" &&
      !failure &&
      (repairs.some(
        (one) =>
          (expectedId && one.span?.source_id === expectedId) ||
          found.some((source) => source.pin?.source_id === one.span?.source_id),
      ) ||
        found.some((source) => repairChoiceIds.has(source.pin?.source_id)) ||
        (hasGlobalSchemaAmbiguity &&
          (item.purpose === "seed_records" ||
            found.some((source) => source.pin?.role === "seed_records"))));
    const status = !review
      ? loadFailed
        ? "unavailable"
        : "reading"
      : SOURCE_STATUS[state] ||
        (failure
          ? "failed"
          : needsRepair
            ? "needs_review"
            : state === "needs_repair" && reviewFailed && !found.length
              ? "not_read"
              : "read");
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

export const isApplyingSourceReview = (
  sourceReview,
  { jobSourceReview = null, jobStage = null } = {},
) => {
  if (sourceReview) {
    if (sourceReview.state !== "reading") return false;
    return Boolean(
      sourceReview.applying ||
        sourceReview.draft_digest ||
        sourceReview.preview?.sources?.length > 0,
    );
  }
  return Boolean(
    jobSourceReview?.applying || jobStage === APPLYING_SOURCES_STAGE,
  );
};

export function approveBlockedBy({
  sourceReview,
  acceptable,
  loadFailed,
  applying = false,
  mutating = false,
  jobSourceReview = null,
  jobStage = null,
}) {
  if (!sourceReview && loadFailed) return "sourcesUnavailable";
  if (
    sourceReview?.state === "accepting" ||
    (!sourceReview && jobSourceReview?.state === "accepting")
  ) {
    return "addingSources";
  }
  if (
    applying ||
    isApplyingSourceReview(sourceReview, { jobSourceReview, jobStage })
  ) {
    return "applyingSources";
  }
  if (mutating) return "readingSources";
  if (!sourceReview) {
    if (jobSourceReview?.failed || jobStage === SOURCE_READ_FAILED_STAGE)
      return "sourceFailed";
    if (
      jobSourceReview?.state === "needs_repair" ||
      jobStage === SOURCE_NEEDS_REPAIR_STAGE
    )
      return "sourceChoices";
    if (jobSourceReview?.state === "cancelled") return "sourceCancelled";
    if (jobSourceReview?.state === "expired") return "sourceExpired";
    if (jobSourceReview?.state === "ready") return "loadingSources";
    return "readingSources";
  }
  if (sourceReview.state === "reading") return "readingSources";
  if (sourceReview.state === "cancelled") return "sourceCancelled";
  if (sourceReview.state === "expired") return "sourceExpired";
  if (sourcesFailed(sourceReview)) return "sourceFailed";
  if (sourceReview.state === "ready" && acceptable == null)
    return "loadingSources";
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
  applyingSources = false,
  mutatingSources = false,
  jobSourceReview = null,
  jobStage = null,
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
        applying: applyingSources,
        mutating: mutatingSources,
        jobSourceReview,
        jobStage,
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
    : sourcesBlock === "applyingSources"
      ? "applying"
      : sourcesBlock === "readingSources"
        ? "reading"
        : sourcesBlock === "loadingSources"
          ? "loading"
          : sourcesBlock === "sourceFailed"
            ? "failed"
            : sourcesBlock === "sourcesUnavailable"
              ? "unavailable"
              : sourcesBlock === "sourceChoices"
                ? "choices"
                : sourcesBlock === "addingSources"
                  ? "adding"
                  : sourcesBlock === "sourceCancelled"
                    ? "cancelled"
                    : sourcesBlock === "sourceExpired"
                      ? "expired"
                      : "ready";
  const sourceSummary = hasSources
    ? {
        state: sourceSummaryState,
        hasPolicy,
        policyRules: policyRuleCount,
      }
    : null;

  if (reviewLoading) {
    const loadingStateByBlock = {
      applyingSources: {
        headerStatus: ENV_STATUS.APPLYING_SOURCES,
        headerLabel: WORKSPACE_COPY.applyingSourcesLabel,
        headerTooltip: WORKSPACE_COPY.applyingSourcesTooltip,
        chatBlockedMessage: REVIEW_COPY.chatByState.applyingSources,
        runBlockedReason: REVIEW_COPY.runBlockedByState.applyingSources,
      },
      readingSources: {
        headerStatus: ENV_STATUS.READING_SOURCES,
        headerLabel: WORKSPACE_COPY.readingSourcesLabel,
        headerTooltip: WORKSPACE_COPY.readingSourcesTooltip,
        chatBlockedMessage: REVIEW_COPY.chatByState.readingSources,
        runBlockedReason: REVIEW_COPY.runBlockedByState.readingSources,
      },
      sourceFailed: {
        headerStatus: ENV_STATUS.SOURCE_FAILED,
        headerLabel: WORKSPACE_COPY.sourceFailedLabel,
        headerTooltip: WORKSPACE_COPY.sourceFailedTooltip,
        chatBlockedMessage: REVIEW_COPY.chatByState.sourceFailed,
        runBlockedReason: REVIEW_COPY.runBlockedByState.sourceFailed,
      },
      sourcesUnavailable: {
        headerStatus: ENV_STATUS.NEEDS_CHANGES,
        headerLabel: REVIEW_COPY.headerLabels.sourcesUnavailable,
        headerTooltip: REVIEW_COPY.approveBlocked.sourcesUnavailable,
        chatBlockedMessage: REVIEW_COPY.chatByState.sourcesUnavailable,
        runBlockedReason: REVIEW_COPY.runBlockedByState.sourcesUnavailable,
      },
      sourceChoices: {
        headerStatus: ENV_STATUS.NEEDS_REVIEW,
        headerLabel: WORKSPACE_COPY.needsReviewLabel,
        headerTooltip: WORKSPACE_COPY.needsReviewTooltip,
        chatBlockedMessage: REVIEW_COPY.chatByState.sourceChoices,
        runBlockedReason: REVIEW_COPY.runBlockedByState.sourceChoices,
      },
    };
    const picked = (hasSources && loadingStateByBlock[sourcesBlock]) || {
      headerStatus: ENV_STATUS.READING,
      headerLabel: REVIEW_COPY.headerLabels.loading,
      headerTooltip: REVIEW_COPY.chatByState.loading,
      chatBlockedMessage: REVIEW_COPY.chatByState.loading,
      runBlockedReason: REVIEW_COPY.runBlockedByState.loading,
    };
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
      ...picked,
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
      : sourcesBlock
        ? REVIEW_COPY.approveBlocked[sourcesBlock]
        : editingOpen
          ? REVIEW_COPY.finishEditing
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
    headerLabel = REVIEW_COPY.headerLabels.cancelled;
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
  } else if (sourcesBlock === "applyingSources") {
    headerStatus = ENV_STATUS.APPLYING_SOURCES;
    headerTooltip = WORKSPACE_COPY.applyingSourcesTooltip;
    chatBlockedMessage = REVIEW_COPY.chatByState.applyingSources;
    runBlockedReason = REVIEW_COPY.runBlockedByState.applyingSources;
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
    headerStatus = ENV_STATUS.NEEDS_CHANGES;
    headerLabel = REVIEW_COPY.headerLabels.sourcesUnavailable;
    headerTooltip = REVIEW_COPY.approveBlocked.sourcesUnavailable;
    chatBlockedMessage = REVIEW_COPY.chatByState.sourcesUnavailable;
    runBlockedReason = REVIEW_COPY.runBlockedByState.sourcesUnavailable;
  } else if (sourcesBlock === "loadingSources") {
    headerStatus = ENV_STATUS.READING;
    headerLabel = REVIEW_COPY.headerLabels.loadingSources;
    headerTooltip = REVIEW_COPY.chatByState.loadingSources;
    chatBlockedMessage = REVIEW_COPY.chatByState.loadingSources;
    runBlockedReason = REVIEW_COPY.runBlockedByState.loadingSources;
  } else if (sourcesBlock === "sourceCancelled") {
    headerStatus = ENV_STATUS.CANCELLED;
    headerLabel = REVIEW_COPY.headerLabels.cancelled;
    headerTooltip = REVIEW_COPY.chatByState.sourceCancelled;
    chatBlockedMessage = REVIEW_COPY.chatByState.sourceCancelled;
    runBlockedReason = REVIEW_COPY.runBlockedByState.sourceCancelled;
  } else if (sourcesBlock === "sourceExpired") {
    headerStatus = ENV_STATUS.EXPIRED;
    headerTooltip = REVIEW_COPY.chatByState.sourceExpired;
    chatBlockedMessage = REVIEW_COPY.chatByState.sourceExpired;
    runBlockedReason = REVIEW_COPY.runBlockedByState.sourceExpired;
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
 * @typedef {object} SourceReviewPanelState
 * @property {string} [reviewId]
 * @property {boolean} [accepting]
 * @property {boolean} [applying]
 * @property {boolean} [cancelling]
 */

/**
 * @typedef {object} SourceReviewStateInput
 * @property {Partial<import("src/generated/api-contracts/api.schemas").HarnessSourceReviewReadApi> | null} [sourceReview]
 * @property {boolean} [sourceLoadFailed]
 * @property {import("../shell/workspaceShell.types").JobSourceReview | null} [jobSourceReview]
 * @property {string | null} [jobStage]
 * @property {SourceReviewPanelState | null} [panelState]
 */

/**
 * Single source of truth for standalone source-review flows (non-design-review
 * agent builds, scratch/template designs, and copy customization).
 *
 * @param {SourceReviewStateInput} [input]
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

  if (!sourceReview && sourceLoadFailed) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.NEEDS_CHANGES,
      headerLabel: REVIEW_COPY.headerLabels.sourcesUnavailable,
      headerTooltip: REVIEW_COPY.approveBlocked.sourcesUnavailable,
      chatEmptyMessage: chat.unavailable.empty,
      chatFrozenReason: chat.unavailable.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourcesUnavailable,
    };
  }
  if (panelState?.cancelling) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.CANCELLING,
      headerTooltip: WORKSPACE_COPY.cancellingTooltip,
      chatEmptyMessage: chat.cancelling.empty,
      chatFrozenReason: chat.cancelling.frozen,
      runBlockedReason: WORKSPACE_COPY.cancellingTooltip,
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
  if (state === "accepted") {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.BUILDING,
      headerTooltip: WORKSPACE_COPY.buildingTooltip,
      chatEmptyMessage: chat.accepted.empty,
      chatFrozenReason: chat.accepted.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.approved,
    };
  }
  if (
    panelState?.applying ||
    isApplyingSourceReview(sourceReview, { jobSourceReview, jobStage })
  ) {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.APPLYING_SOURCES,
      headerTooltip: WORKSPACE_COPY.applyingSourcesTooltip,
      chatEmptyMessage: chat.applying.empty,
      chatFrozenReason: chat.applying.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.applyingSources,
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
      headerLabel: REVIEW_COPY.headerLabels.cancelled,
      headerTooltip: chat.cancelled.empty,
      chatEmptyMessage: chat.cancelled.empty,
      chatFrozenReason: chat.cancelled.frozen,
      runBlockedReason: chat.cancelled.empty,
    };
  }
  if (state === "expired") {
    return {
      canApprove: false,
      headerStatus: ENV_STATUS.EXPIRED,
      headerTooltip: chat.expired.empty,
      chatEmptyMessage: chat.expired.empty,
      chatFrozenReason: chat.expired.frozen,
      runBlockedReason: chat.expired.empty,
    };
  }
  if (state === "ready") {
    if (!sourceReview && panelState == null) {
      return {
        canApprove: false,
        headerStatus: ENV_STATUS.READING,
        headerLabel: REVIEW_COPY.headerLabels.loadingSources,
        headerTooltip: chat.loading.empty,
        chatEmptyMessage: chat.loading.empty,
        chatFrozenReason: chat.loading.frozen,
        runBlockedReason: REVIEW_COPY.runBlockedByState.loadingSources,
      };
    }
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
