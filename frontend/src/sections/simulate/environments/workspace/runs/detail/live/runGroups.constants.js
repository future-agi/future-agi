import {
  LIVE_RUN_STATUS,
  RUN_GROUP_MEMBER_CREATE_STATUS,
} from "src/api/simulate-environments/runGroups";

export const RUN_GROUP_MEMBER_STATUS_LABELS = Object.freeze({
  [LIVE_RUN_STATUS.QUEUED]: "Queued",
  [LIVE_RUN_STATUS.RUNNING]: "Running",
  [LIVE_RUN_STATUS.STOP_REQUESTED]: "Stop requested",
  [LIVE_RUN_STATUS.STOPPED]: "Stopped",
  [LIVE_RUN_STATUS.STOP_UNCONFIRMED]: "Stop not confirmed",
  [LIVE_RUN_STATUS.CLEANUP_FAILED]: "Cleanup failed",
  [LIVE_RUN_STATUS.COMPLETED]: "Completed",
  [LIVE_RUN_STATUS.FAILED]: "Failed",
  [LIVE_RUN_STATUS.INTERRUPTED]: "Interrupted",
});

export const RUN_GROUP_COPY = Object.freeze({
  menu: {
    title: "Run in more environments",
    hint: "One run per environment, started together and read side by side.",
    hintWithCount: (otherCount) => {
      if (otherCount <= 0) {
        return "No other environments test this agent yet.";
      }
      const noun = otherCount === 1 ? "environment tests" : "environments test";
      return `${otherCount} other ${noun} this agent — a change can fix one and break another.`;
    },
    noAgentHint:
      "Connect an agent to this environment to run it across more environments.",
    unsavedHint: "Available once the environment is saved in your workspace.",
  },
  picker: {
    title: "Run in more environments",
    subtitle:
      "The same agent version in each — one run per environment, started together and read side by side. Each costs what its own run would.",
    currentBadge: "Current environment",
    agentVersionBadge: (label) => `Agent ${label}`,
    agentVersionLoading: "Resolving agent version…",
    agentVersionError:
      "Couldn't load the shared agent version to run across environments.",
    agentVersionUnavailable:
      "This environment doesn't have a pinned agent version to share across environments yet.",
    searchPlaceholder: "Filter environments…",
    loading: "Loading environments…",
    loadError: "Couldn't load environments.",
    retryLoad: "Retry",
    noAgentConnected:
      "Connect an agent to this environment before running across more environments.",
    emptyList: "No other environments test this agent yet.",
    emptySearch: "No matching environments for this agent.",
    pickAtLeastOne: "Pick at least one",
    runsSummary: (totalCount) => `${totalCount} runs, side by side`,
    trialsSummary: (trials) =>
      `${trials} ${trials === 1 ? "repeat" : "repeats"} per scenario`,
    maxLimitNotice: (maxCount) =>
      `You can run up to ${maxCount} environments in one group.`,
    pendingSubmissionNotice:
      "Previous submission wasn't confirmed — retrying replays the exact same environments, settings, and request key so runs aren't duplicated.",
    discardPending: "Discard",
    pageSummary: (page, totalPages) => `Page ${page} of ${totalPages}`,
    previousPage: "Previous",
    nextPage: "Next",
    cancel: "Cancel",
    submitLabel: (totalCount) =>
      totalCount > 1 ? `Run in ${totalCount}` : "Run in environments",
    submittingLabel: "Starting…",
    partialFailureTitle: (startedCount, totalCount) =>
      `${startedCount} of ${totalCount} runs started`,
    partialFailureNotice: (startedCount, totalCount, summary) =>
      `${startedCount} of ${totalCount} environments started. ${summary}`,
    allFailedTitle: "No runs started",
    openStartedRun: "Open started run",
    genericFailureMessage: "Could not start this environment run.",
    requestFailedFallback: "Couldn't start the run group. Please try again.",
    scenarioCount: (count) =>
      `${count} ${count === 1 ? "scenario" : "scenarios"}`,
  },
  bar: {
    regionLabel: "Run group",
    title: (memberCount) =>
      `Run group · ${memberCount} ${memberCount === 1 ? "environment" : "environments"}`,
    failedCount: (failedCount) => `${failedCount} failed to start`,
    currentLabel: "Viewing",
    failedToStart: "Failed to start",
    failedDetail: (environmentName, message) =>
      `${environmentName} didn't start: ${message}`,
    loading: (memberCount) =>
      `Run group · ${memberCount} ${memberCount === 1 ? "environment" : "environments"} · Loading members…`,
    loadError: (memberCount) =>
      `Run group · ${memberCount} ${memberCount === 1 ? "environment" : "environments"} · Couldn't load sibling runs.`,
    staleNotice:
      "Live group status couldn't refresh — showing last known counts.",
    retryRefresh: "Retry",
    retryingRefresh: "Retrying…",
  },
});

export function sortRunGroupMembers(members) {
  if (!Array.isArray(members)) {
    return [];
  }
  return [...members].sort(
    (left, right) => (left?.position ?? 0) - (right?.position ?? 0),
  );
}

export function isRunGroupMemberFailedToStart(member) {
  if (!member) {
    return false;
  }
  return (
    Boolean(member.error) ||
    (member.status === LIVE_RUN_STATUS.FAILED && !member.test_execution_id)
  );
}

export function canNavigateToRunGroupMember(member) {
  return Boolean(
    member?.environment_id &&
      member?.run_test_id &&
      member?.test_execution_id &&
      !isRunGroupMemberFailedToStart(member),
  );
}

export function memberStatusLabelOf(member) {
  if (isRunGroupMemberFailedToStart(member)) {
    return RUN_GROUP_COPY.bar.failedToStart;
  }
  return (
    RUN_GROUP_MEMBER_STATUS_LABELS[member?.status] ??
    RUN_GROUP_MEMBER_STATUS_LABELS[LIVE_RUN_STATUS.QUEUED]
  );
}

export function formatMemberCountsSummary(member) {
  if (isRunGroupMemberFailedToStart(member)) {
    return (
      member?.error?.message || RUN_GROUP_COPY.picker.genericFailureMessage
    );
  }
  const counts = member?.counts;
  if (!counts || typeof counts.total !== "number" || counts.total <= 0) {
    return null;
  }
  const parts = [`${counts.done}/${counts.total} done`];
  if (counts.passed > 0) {
    parts.push(`${counts.passed} passed`);
  }
  if (counts.failed > 0) {
    parts.push(`${counts.failed} failed`);
  }
  if (counts.not_scored > 0) {
    parts.push(`${counts.not_scored} not scored`);
  }
  if (counts.interrupted > 0) {
    parts.push(`${counts.interrupted} interrupted`);
  }
  return parts.join(" · ");
}

export function summarizeRunGroupCreateResponse(
  response,
  environmentNamesById = new Map(),
) {
  const runs = Array.isArray(response?.runs) ? response.runs : [];
  const startedRuns = [];
  const failedRuns = [];

  for (const run of runs) {
    const environmentName =
      environmentNamesById.get(run.environment_id) || run.environment_id;
    const hasStartedIds = Boolean(
      run.environment_id && run.run_test_id && run.test_execution_id,
    );
    const isFailed =
      run.status === RUN_GROUP_MEMBER_CREATE_STATUS.FAILED ||
      Boolean(run.error) ||
      !hasStartedIds;

    if (isFailed) {
      failedRuns.push({
        environmentId: run.environment_id,
        environmentName,
        code: run.error?.code ?? null,
        message:
          run.error?.message || RUN_GROUP_COPY.picker.genericFailureMessage,
      });
    } else if (
      run.status === RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED ||
      hasStartedIds
    ) {
      startedRuns.push({
        environmentId: run.environment_id,
        environmentName,
        runTestId: run.run_test_id,
        testExecutionId: run.test_execution_id,
      });
    }
  }

  return {
    groupId: response?.group_id ?? null,
    totalCount: runs.length,
    startedRuns,
    failedRuns,
  };
}
