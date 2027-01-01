import { useEffect, useRef } from "react";
import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import camelCase from "lodash/camelCase";
import axios from "src/utils/axios";
import { getApiErrorData } from "src/utils/apiError";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { INTERACTIVE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";
import { invalidateRlTraining } from "src/api/rl-training/keys";
import {
  benchmarkReleaseFromApi,
  upstreamUpdateFromApi,
} from "src/api/harness/publicBenchmarks.adapters";
import { useDebounce } from "src/hooks/use-debounce";
import {
  designAnswersKey,
  isDesignEnvId,
  readDesignAnswers,
} from "src/api/simulate-environments/designDrafts";
import {
  myEnvironmentsListKey,
  refreshEnvironmentViews,
} from "src/api/simulate-environments/environmentViews";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import { agentKeys } from "src/api/agents/agentKeys";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

/**
 * The version history of one environment: its agent, environment and scenario
 * suite versions, each version's diff, and a suite version's scenarios.
 *
 * The endpoints answer 404 while versioning is switched off, so every read is
 * gated on `enabled` — the workspace passes `env.versioning.enabled`. The writes
 * move a default to another version, and set aside, re-check or re-credential an
 * agent version. Nudges propose rebuilding the environment (or its scenarios)
 * after its agent (or environment) changed; they can be listed and skipped.
 * Edits made while versioning is on wait as unsaved changes (drafts) until
 * they are saved together or discarded.
 */

/**
 * A version id per piece; a piece left out takes its default.
 * @typedef {Record<string, string | null | undefined>} VersionPicks
 */
/**
 * What useEnvironmentVersions answers: the three lists plus what is read off them.
 * @typedef {Record<"agent" | "environment" | "suite", ReturnType<typeof versionFromApi>[]> & {
 *   defaults: Record<"agent" | "environment" | "suite", ReturnType<typeof versionFromApi> | null>,
 *   empty: boolean,
 *   lockedVersions: ReturnType<typeof lockedVersionFromApi>[],
 *   benchmarkRelease: ReturnType<typeof benchmarkReleaseFromApi>,
 *   upstreamUpdate: ReturnType<typeof upstreamUpdateFromApi>,
 * }} EnvironmentVersions
 */

export const VERSION_PIECES = ["agent", "environment", "suite"];
export const MOVABLE_PIECES = ["agent", "environment", "suite"];

const versionsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/versions/", { id: envId });
const versionDiffPath = (envId, piece, versionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/versions/{piece}/{version_id}/diff/",
    { id: envId, piece, version_id: versionId },
  );
const suiteMembersPath = (envId, versionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/versions/suite/{version_id}/members/",
    { id: envId, version_id: versionId },
  );
const suiteMembersPagePath = (envId, versionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/versions/suite/{version_id}/members/page/",
    { id: envId, version_id: versionId },
  );

const lockPreviewPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/versions/lock-preview/", {
    id: envId,
  });
const lockVersionPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/versions/lock/", {
    id: envId,
  });
const unlockVersionPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/versions/unlock/", {
    id: envId,
  });
const moveDefaultPath = (envId, piece, versionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/versions/{piece}/{version_id}/default/",
    { id: envId, piece, version_id: versionId },
  );

const agentVersionsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/versions/agent/", {
    id: envId,
  });
const discardAgentPath = (envId, versionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/versions/agent/{version_id}/discard/",
    { id: envId, version_id: versionId },
  );
const retryAgentPath = (envId, versionId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/versions/agent/{version_id}/retry/",
    { id: envId, version_id: versionId },
  );
const secretValuesPath = () =>
  apiPath("/simulate/api/harness-jobs/secret-values/");

const nudgesPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/nudges/", { id: envId });
const answerNudgePath = (envId, nudgeId) =>
  apiPath("/simulate/api/harness-environments/{id}/nudges/{nudge_id}/answer/", {
    id: envId,
    nudge_id: nudgeId,
  });
const stopNudgePath = (envId, nudgeId) =>
  apiPath("/simulate/api/harness-environments/{id}/nudges/{nudge_id}/stop/", {
    id: envId,
    nudge_id: nudgeId,
  });

const draftsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/", { id: envId });
const saveDraftsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/save/", {
    id: envId,
  });
const draftReviewPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/review/", {
    id: envId,
  });
const reviewDecisionsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/review/decisions/", {
    id: envId,
  });
const validateDraftsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/validate/", {
    id: envId,
  });
const discardDraftPath = (envId, piece) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/{piece}/", {
    id: envId,
    piece,
  });

const handEditsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/drafts/hand-edits/", {
    id: envId,
  });
const undoHandEditPath = (envId, editId) =>
  apiPath(
    "/simulate/api/harness-environments/{id}/drafts/hand-edits/{edit_id}/undo/",
    { id: envId, edit_id: editId },
  );

const actorsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/actors/", { id: envId });
const actorPath = (envId, actorId) =>
  apiPath("/simulate/api/harness-environments/{id}/actors/{actor_id}/", {
    id: envId,
    actor_id: actorId,
  });

const actorLimitsPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/actor-limits/", {
    id: envId,
  });
const acceptUnresolvedPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/actor-unresolved/accept/", {
    id: envId,
  });
const environmentFilesPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/files/", { id: envId });

const fileRolePath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/files/role/", {
    id: envId,
  });

const actorValidationPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/actor-validation/", {
    id: envId,
  });

const runPlanPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/run-plan/", { id: envId });

// A run's version picks ({agent, environment, suite} → version id) as request
// fields; a piece left unpicked is left out, so the server uses its default.
/** @param {VersionPicks | null} [picks] */
export const versionPickFields = (picks = {}) =>
  Object.fromEntries(
    VERSION_PIECES.filter((piece) => picks?.[piece]).map((piece) => [
      `${piece}_version_id`,
      picks[piece],
    ]),
  );

/**
 * @param {string} envId
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessVersionsApi>}
 */
export const getEnvironmentVersions = async (envId, { signal } = {}) =>
  (await axios.get(versionsPath(envId), { signal })).data;

/**
 * @param {string} envId
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessLockPreviewApi>}
 */
export const getLockPreview = async (envId, { signal } = {}) =>
  (await axios.get(lockPreviewPath(envId), { signal })).data;

export const getVersionDiff = async (
  envId,
  piece,
  versionId,
  against,
  { signal } = {},
) =>
  isDesignEnvId(envId)
    ? null
    : (
        await axios.get(versionDiffPath(envId, piece, versionId), {
          params: against ? { against } : undefined,
          signal,
        })
      ).data;

export const getSuiteMembers = async (envId, versionId, { signal } = {}) =>
  isDesignEnvId(envId)
    ? []
    : (await axios.get(suiteMembersPath(envId, versionId), { signal })).data;

// The default the user saw rides along; a newer one refuses the move (409).
export const moveDefault = async (envId, piece, versionId, expectedDefaultId) =>
  (
    await axios.post(moveDefaultPath(envId, piece, versionId), {
      expected_default_id: expectedDefaultId ?? null,
    })
  ).data;

// The default pair the user saw rides along; a newer one refuses the lock (409).
/**
 * @param {string} envId
 * @param {{ environmentVersionId: string | null, suiteVersionId: string | null }} pair
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessVersionsApi>}
 */
export const lockVersion = async (
  envId,
  { environmentVersionId, suiteVersionId },
) =>
  (
    await axios.post(lockVersionPath(envId), {
      environment_version_id: environmentVersionId,
      suite_version_id: suiteVersionId,
    })
  ).data;

/**
 * @param {string} envId
 * @param {string} lockedVersionId
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessVersionsApi>}
 */
export const unlockVersion = async (envId, lockedVersionId) =>
  (
    await axios.post(unlockVersionPath(envId), {
      locked_version_id: lockedVersionId,
    })
  ).data;

export const discardAgentVersion = async (envId, versionId) =>
  (await axios.post(discardAgentPath(envId, versionId), {})).data;

export const retryAgentVersion = async (envId, versionId) =>
  (await axios.post(retryAgentPath(envId, versionId), {})).data;

// New credential values (and staged credential files) for the environment's
// agent: the answer is the new agent version, checked next.
export const changeCredentials = async (envId, environmentValues, files) =>
  (
    await axios.post(secretValuesPath(), {
      environment_id: envId,
      environment_values: environmentValues,
      ...(files?.length ? { files } : {}),
    })
  ).data;

// A new upload, prompt or settings for the environment's agent: the answer is
// the new agent version, checked next.
export const createAgentVersion = async (envId, body) =>
  (await axios.post(agentVersionsPath(envId), body)).data;

// The run plan's scenario list reads this many at a time.
export const SUITE_MEMBERS_PAGE = 50;

// One page of a suite version's scenarios matching `search`, only the split's when given: {items, next, total}.
// A split resolves against the picked environment and agent versions; the server refuses picks without a split.
/**
 * @param {string} envId
 * @param {string} versionId
 * @param {{
 *   search?: string,
 *   split?: string | null,
 *   cursor?: string | number | null,
 *   picks?: VersionPicks | null,
 *   signal?: AbortSignal,
 * }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessSuiteMemberPageApi>}
 */
export const getSuiteMembersPage = async (
  envId,
  versionId,
  { search = "", split = null, cursor = 0, picks = {}, signal } = {},
) =>
  (
    await axios.get(suiteMembersPagePath(envId, versionId), {
      signal,
      params: {
        limit: SUITE_MEMBERS_PAGE,
        ...(search ? { search } : {}),
        ...(split
          ? {
              split,
              ...versionPickFields({
                agent: picks?.agent,
                environment: picks?.environment,
              }),
            }
          : {}),
        ...(cursor ? { cursor } : {}),
      },
    })
  ).data;

/**
 * No scenarioKeys means every scenario, less excludeKeys when given, or every scenario of the split.
 * @param {string} envId
 * @param {VersionPicks | null} [picks]
 * @param {string[] | null} [scenarioKeys]
 * @param {string | null} [split]
 * @param {string[] | null} [excludeKeys]
 * @param {number | null} [trials]
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessRunPlanApi>}
 */
export const getRunPlan = async (
  envId,
  picks,
  scenarioKeys,
  split = null,
  excludeKeys = null,
  trials = null,
  { signal } = {},
) =>
  (
    await axios.get(runPlanPath(envId), {
      signal,
      params: {
        ...versionPickFields(picks),
        ...(scenarioKeys ? { scenario_keys: scenarioKeys.join(",") } : {}),
        ...(!scenarioKeys && excludeKeys?.length
          ? { exclude_scenario_keys: excludeKeys.join(",") }
          : {}),
        ...(split ? { split } : {}),
        ...(trials != null && trials > 1 ? { trials } : {}),
      },
    })
  ).data;

export const getNudges = async (envId, { signal } = {}) =>
  (await axios.get(nudgesPath(envId), { signal })).data;

// Exactly one of a yes/no answer or a fix/policy change kind is sent.
export const answerNudge = async (envId, nudgeId, { answer, changeKind }) =>
  (
    await axios.post(
      answerNudgePath(envId, nudgeId),
      changeKind ? { change_kind: changeKind } : { answer },
    )
  ).data;

export const stopNudge = async (envId, nudgeId) =>
  (await axios.post(stopNudgePath(envId, nudgeId), {})).data;

// A read that never answers would hold every later poll behind it, so it times out.
export const getDrafts = async (envId, { signal } = {}) =>
  (
    await axios.get(draftsPath(envId), {
      signal,
      timeout: INTERACTIVE_REQUEST_TIMEOUT_MS,
    })
  ).data;

// Each draft carries the default it started from and the revision the user
// saw; a newer edit or default refuses the save (409).
// A plain Save; reviewed drafts carry the review digest the person saw and the new version's name.
export const saveDrafts = async (
  envId,
  { drafts, idempotencyKey, reviewDigest, name },
) =>
  (
    await axios.post(saveDraftsPath(envId), {
      drafts,
      idempotency_key: idempotencyKey,
      ...(reviewDigest ? { expected_review_digest: reviewDigest } : {}),
      ...(name ? { name } : {}),
    })
  ).data;

export const getDraftReview = async (envId, { signal } = {}) =>
  (await axios.get(draftReviewPath(envId), { signal })).data;

// Decide changes in the review: [{ id | kind | remaining, decision: "accepted" | "rejected" }], sent with the
// revisions the person saw. Answers the whole review again, with a new digest.
export const decideReviewChanges = async (
  envId,
  { expectedRevisions, decisions },
) =>
  (
    await axios.post(reviewDecisionsPath(envId), {
      expected_revisions: expectedRevisions,
      decisions,
    })
  ).data;

// Build candidate versions from the reviewed drafts and start validating them.
export const validateDrafts = async (
  envId,
  { expectedRevisions, expectedReviewDigest },
) =>
  (
    await axios.post(validateDraftsPath(envId), {
      expected_revisions: expectedRevisions,
      ...(expectedReviewDigest
        ? { expected_review_digest: expectedReviewDigest }
        : {}),
    })
  ).data;

// Save the versions Validate built, once their validation is ready.
export const saveCandidates = async (
  envId,
  { candidates, expectedReviewDigest, name, idempotencyKey },
) =>
  (
    await axios.post(saveDraftsPath(envId), {
      candidates: {
        environment_version_id: candidates.environmentVersionId,
        suite_version_id: candidates.suiteVersionId,
      },
      ...(expectedReviewDigest
        ? { expected_review_digest: expectedReviewDigest }
        : {}),
      ...(name ? { name } : {}),
      idempotency_key: idempotencyKey,
    })
  ).data;

export const discardDraft = async (envId, piece) =>
  (await axios.delete(discardDraftPath(envId, piece))).data;

/** The cast the next run uses: the draft's when there is one. */
export const getActors = async (envId, { signal } = {}) =>
  (await axios.get(actorsPath(envId), { signal })).data;
/** One actor's view; 404 `actor_not_found` for an unknown id. */
export const getActorView = async (envId, actorId, { signal } = {}) =>
  (await axios.get(actorPath(envId, actorId), { signal })).data;
/**
 * Create, replace or delete one actor in the draft; resolves to the cast. A stale `revision` is `draft_changed`.
 */
export const editActor = async (
  envId,
  { op, changes, id, actorId, revision, shareActions },
) => {
  const extra = {
    ...(shareActions?.length ? { share_actions: shareActions } : {}),
    expected_revision: revision,
  };
  if (op === "create") {
    return (
      await axios.post(actorsPath(envId), {
        changes,
        ...(id ? { id } : {}),
        ...extra,
      })
    ).data;
  }
  if (op === "replace") {
    return (await axios.put(actorPath(envId, actorId), { changes, ...extra }))
      .data;
  }
  return (
    await axios.delete(actorPath(envId, actorId), {
      params: { expected_revision: revision },
    })
  ).data;
};

/** Checks an actor edit without writing it; resolves to `{problems, conflicts, suggested_id, over_by}`. */
export const checkActor = async (
  envId,
  { op, changes, id, actorId, shareActions },
) =>
  (
    await axios.post(actorValidationPath(envId), {
      op,
      ...(op === "create" ? {} : { actor_id: actorId }),
      ...(op === "delete" ? {} : { changes }),
      ...(id ? { id } : {}),
      ...(shareActions?.length ? { share_actions: shareActions } : {}),
    })
  ).data;

// Each limit is a number, or null for no limit.
export const setActorLimits = async (envId, { limits, revision }) =>
  (
    await axios.put(actorLimitsPath(envId), {
      limits,
      expected_revision: revision,
    })
  ).data;

/**
 * One hand edit of the environment draft's contract; resolves to the drafts. Sends only the keys its kind and op take:
 * a key names the target of an edit or removal (never the objective), a text is new words (never a tool's), and a tool
 * edit sends `tool_fields`.
 */
export const handEdit = async (
  envId,
  { revision, kind, op, key, text, toolFields },
) => {
  const isTool = kind === "tool";
  return (
    await axios.post(handEditsPath(envId), {
      expected_revision: revision,
      kind,
      op,
      ...(kind !== "objective" && op !== "add" ? { key } : {}),
      ...(!isTool && op !== "remove" ? { text } : {}),
      ...(isTool && op === "edit" ? { tool_fields: toolFields } : {}),
    })
  ).data;
};

// Undo one hand edit; resolves to the drafts.
export const undoHandEdit = async (envId, { editId, revision }) =>
  (
    await axios.post(undoHandEditPath(envId, editId), {
      expected_revision: revision,
    })
  ).data;

export const acceptUnresolved = async (envId, { policy, revision }) =>
  (
    await axios.post(acceptUnresolvedPath(envId), {
      policy,
      expected_revision: revision,
    })
  ).data;

export const uploadEnvironmentFile = async (
  envId,
  { file, kind, revision },
) => {
  const form = new FormData();
  form.append("file", file);
  form.append("kind", kind);
  if (revision != null) form.append("expected_revision", String(revision));
  return (await axios.post(environmentFilesPath(envId), form)).data;
};

// Give one attached file its role (policy, seed_records or evaluator_only); resolves to the cast.
export const setFileRole = async (envId, { path, role, revision }) =>
  (
    await axios.post(fileRolePath(envId), {
      path,
      role,
      ...(revision != null ? { expected_revision: revision } : {}),
    })
  ).data;

export const ENVIRONMENT_VERSIONS_KEY = ["harness-env-versions"];
export const environmentVersionsKey = (envId) => [
  ...ENVIRONMENT_VERSIONS_KEY,
  envId,
];
export const versionDiffKey = (envId, piece, versionId, against) => [
  ...environmentVersionsKey(envId),
  "diff",
  piece,
  versionId,
  against || null,
];
export const suiteMembersKey = (envId, versionId) => [
  ...environmentVersionsKey(envId),
  "members",
  versionId,
];

// Under the versions, so whatever refreshes them (a default move, a draft save)
// refreshes the preview too.
export const lockPreviewKey = (envId) => [
  ...environmentVersionsKey(envId),
  "lock-preview",
];

export const nudgesKey = (envId) => [
  ...environmentVersionsKey(envId),
  "nudges",
];

export const draftsKey = (envId) => [
  ...environmentVersionsKey(envId),
  "drafts",
];
// Under the drafts so a drafts refresh also refreshes the cast.
export const actorsKey = (envId) => [...draftsKey(envId), "actors"];
export const actorViewKey = (envId, actorId) => [...actorsKey(envId), actorId];

/**
 * @param {string | null | undefined} envId
 * @param {VersionPicks | null} [picks]
 * @param {string[] | null} [scenarioKeys]
 * @param {string | null} [split]
 * @param {string[] | null} [excludeKeys]
 * @param {number | null} [trials]
 */
export const runPlanKey = (
  envId,
  picks = {},
  scenarioKeys = null,
  split = null,
  excludeKeys = null,
  trials = null,
) => [
  ...environmentVersionsKey(envId),
  "run-plan",
  ...VERSION_PIECES.map((piece) => picks?.[piece] || null),
  scenarioKeys,
  split,
  ...(excludeKeys?.length ? [excludeKeys] : []),
  ...(trials != null && trials > 1 ? [trials] : []),
];

/**
 * A failed request as the axios layer rejects with it: the answer's own fields, and its status.
 * @typedef {{
 *   statusCode?: number,
 *   error?: string,
 *   code?: string,
 *   message?: string,
 *   detail?: string,
 *   response?: { status?: number },
 * }} RequestError
 */

/** @param {RequestError | null | undefined} error */
const errorStatus = (error) => error?.statusCode ?? error?.response?.status;

/**
 * The server switched versioning off after this page loaded: treat it as off,
 * not as a failure worth retrying.
 * @param {RequestError | null | undefined} error
 */
export const isVersioningDisabled = (error) =>
  errorStatus(error) === 404 && error?.error === "versioning_disabled";
// An environment started from a ready one plays its sealed release, which was proved
// when it was sealed: readiness has nothing to check.
export const isReadinessNotApplicable = (error) =>
  errorStatus(error) === 404 && error?.error === "readiness_not_applicable";
/**
 * A 404 means versioning is off or the environment is gone; asking again won't help.
 * @param {number} failureCount
 * @param {RequestError} error
 */
const retryUnlessNotFound = (failureCount, error) =>
  errorStatus(error) !== 404 && failureCount < 2;
/**
 * A refused plan answers the same way every time; only a server or network
 * failure is worth asking again.
 * @param {number} failureCount
 * @param {RequestError} error
 */
export const retryServerFailures = (failureCount, error) => {
  const status = errorStatus(error);
  return (status === undefined || status >= 500) && failureCount < 2;
};

/** @param {ServedVersion} [item] */
export const versionFromApi = (item = {}) => ({
  id: item.id,
  label: item.label || null,
  name: item.name || null,
  status: item.status || "active",
  candidateState: item.candidate_state || null,
  isDefault: Boolean(item.is_default),
  createdAt: item.created_at || null,
  createdBy: item.created_by?.name || null,
  origin: item.origin || null,
  summary: item.summary || "",
  hash: item.hash || null,
  parentId: item.parent_id || null,
  derivedFromAgentVersionId: item.derived_from_agent_version_id || null,
  scenarioCount: item.scenario_count ?? null,
  source: item.source || null,
  sourceKind: item.source_kind || null,
  bundleDigest: item.bundle_digest || null,
  builtAt: item.built_at || null,
  prompt: item.prompt ?? null,
  preflightStatus: item.preflight_status || null,
  preflightReport: item.preflight_report || null,
  preflightedAt: item.preflighted_at || null,
  checkStartedAt: item.check_started_at || null,
  credentialNames: Array.isArray(item.credential_names)
    ? item.credential_names
    : null,
  requiredVariableNames: Array.isArray(item.required_variable_names)
    ? item.required_variable_names
    : null,
  activationOutcome: item.activation_outcome || null,
  requestedHere: Boolean(item.requested_here),
  // Null when the server says nothing: only agent versions always carry it.
  pickable: item.pickable ?? null,
  discardable: Boolean(item.discardable),
  savedWithoutCheck: Boolean(item.saved_without_check),
});

/** @param {import("src/generated/api-contracts/api.schemas").HarnessLockedVersionApi} [item] */
export const lockedVersionFromApi = (item = {}) => ({
  id: item.id,
  label: item.label,
  environmentVersionId: item.environment_version_id,
  environmentLabel: item.environment_label || null,
  suiteVersionId: item.suite_version_id,
  suiteLabel: item.suite_label || null,
  lockedAt: item.locked_at || null,
  lockedBy: item.locked_by?.name || null,
  unlockedAt: item.unlocked_at || null,
  unlockedBy: item.unlocked_by?.name || null,
  train: item.train ?? 0,
  test: item.test ?? 0,
  ...readyLine(item),
});

// For an environment started from a ready one: the ready release whose own split the
// lock takes, and whether its scores are comparable with every other lock of it
// (false for a copy or an edit of its scenarios). Null for any other lock.
/** @param {Pick<import("src/generated/api-contracts/api.schemas").HarnessLockedVersionApi, "ready_release" | "comparable_with_ready">} item */
const readyLine = (item) => ({
  readyRelease: item.ready_release
    ? { ...item.ready_release, name: item.ready_release.name || "" }
    : null,
  comparableWithReady: item.comparable_with_ready ?? null,
});

/**
 * The locked version of an environment and scenario version pair, or null.
 * @param {ReturnType<typeof lockedVersionFromApi>[] | null | undefined} lockedVersions
 * @param {string | null | undefined} environmentVersionId
 * @param {string | null | undefined} suiteVersionId
 */
export const currentLockedVersion = (
  lockedVersions,
  environmentVersionId,
  suiteVersionId,
) =>
  (lockedVersions || []).find(
    (lockedVersion) =>
      !lockedVersion.unlockedAt &&
      lockedVersion.environmentVersionId === environmentVersionId &&
      lockedVersion.suiteVersionId === suiteVersionId,
  ) || null;

/**
 * Whether the default pair can be locked now, why not, and its splits.
 * Keep an absent lock preview as null (version skew) rather than fabricating a
 * blocked preview.
 * @param {(Partial<import("src/generated/api-contracts/api.schemas").HarnessLockPreviewApi> & { reference_status?: string | null }) | null} [item]
 */
export const lockFromApi = (item) => {
  if (
    !item ||
    typeof item !== "object" ||
    (!item.environment_version_id &&
      !item.suite_version_id &&
      item.can_lock === undefined)
  ) {
    return null;
  }
  return {
    environmentVersionId: item.environment_version_id || null,
    suiteVersionId: item.suite_version_id || null,
    proved: Boolean(item.proved),
    referenceStatus: item.reference_status ?? null,
    canLock: Boolean(item.can_lock),
    refusal: item.refusal || null,
    train: item.train ?? null,
    test: item.test ?? null,
    testTarget: item.test_target ?? null,
    ...readyLine(item),
  };
};

// A check still pending after this long is stuck: offered again, not polled.
export const STUCK_AFTER_MS = 15 * 60 * 1000;
// The check's latest start: the version's creation, its last check, or the
// latest time its check was asked for again, as the server recorded it.
export const lastCheckStart = (version) =>
  Math.max(
    0,
    ...[version.createdAt, version.preflightedAt, version.checkStartedAt]
      .filter(Boolean)
      .map((at) => new Date(at).getTime()),
  );
export const isStuck = (version) => {
  if (version.preflightStatus !== "pending") return false;
  const started = lastCheckStart(version);
  return started > 0 && Date.now() - started > STUCK_AFTER_MS;
};

// A check this environment asked for that is still running and not stuck.
export const checkRunning = (version) =>
  version.preflightStatus === "pending" &&
  version.requestedHere &&
  !isStuck(version);
// A check this environment waits on: one still running, or one that passed
// and whose move of the default is not recorded yet.
export const awaitedCheck = (version) =>
  checkRunning(version) ||
  (version.preflightStatus === "passed" &&
    version.requestedHere &&
    !version.isDefault &&
    !version.activationOutcome &&
    Boolean(version.preflightedAt) &&
    Date.now() - new Date(version.preflightedAt).getTime() < STUCK_AFTER_MS);

// The list is asked again until every awaited check lands.
const PREFLIGHT_POLL_MS = 5000;
const awaitsCheck = (data) =>
  Array.isArray(data?.agent) &&
  data.agent.some((item) => awaitedCheck(versionFromApi(item)));

// The server keeps and sends discarded versions; the History tab and the
// header's version list leave them out.
export const isDiscarded = (version) => version?.status === "discarded";

// A hand move of the default agent waits on its pair check (about 15 minutes), so the list is asked again slower.
const MOVE_POLL_MS = 15000;

// The newest agent version whose move to the default waits on its check with this environment, or null.
export const movingAgent = (agentVersions) =>
  (agentVersions || []).find(
    (version) =>
      version.activationOutcome === "validating" &&
      !version.isDefault &&
      version.status === "active",
  ) ?? null;

const awaitsMove = (data) =>
  Array.isArray(data?.agent) &&
  Boolean(movingAgent(data.agent.map(versionFromApi)));

// Only an active version that is not already the default can become it; an
// agent version only when the server says it can be picked here, any other one
// unless the server says it can't (a release-backed one).
export const canMakeDefault = (piece, version) =>
  MOVABLE_PIECES.includes(piece) &&
  version?.status === "active" &&
  (piece === "agent"
    ? version.pickable === true
    : version.pickable !== false) &&
  !version.isDefault;

/** @typedef {{ id: string, status?: string } & Partial<Omit<import("src/generated/api-contracts/api.schemas").HarnessVersionApi, "id" | "status">>} ServedVersion */

/**
 * The three lists plus each piece's default, so readers never search for it. A
 * field a row leaves out reads as its default.
 * @param {(
 *   Omit<Partial<import("src/generated/api-contracts/api.schemas").HarnessVersionsApi>, "agent" | "environment" | "suite">
 *   & { agent?: ServedVersion[], environment?: ServedVersion[], suite?: ServedVersion[] }
 * ) | null} [data]
 * @returns {EnvironmentVersions}
 */
export const toVersions = (data = {}) => {
  const lists = Object.fromEntries(
    VERSION_PIECES.map((piece) => [
      piece,
      (Array.isArray(data?.[piece]) ? data[piece] : []).map(versionFromApi),
    ]),
  );
  const defaults = Object.fromEntries(
    VERSION_PIECES.map((piece) => [
      piece,
      lists[piece].find((version) => version.isDefault) || null,
    ]),
  );
  const empty = VERSION_PIECES.every((piece) => lists[piece].length === 0);
  const lockedVersions = (
    Array.isArray(data?.locked_versions) ? data.locked_versions : []
  ).map(lockedVersionFromApi);
  return {
    ...lists,
    defaults,
    empty,
    lockedVersions,
    benchmarkRelease: benchmarkReleaseFromApi(data?.benchmark_release),
    upstreamUpdate: upstreamUpdateFromApi(data?.upstream_update),
  };
};

/**
 * @param {string | null | undefined} envId
 * @param {{ enabled?: boolean }} [options]
 */
export function useEnvironmentVersions(envId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId) && enabled;
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    dedupeKey: environmentVersionsKey(envId),
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING &&
        (!event.environment_id || event.environment_id === String(envId))) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        (event.job_id === String(envId) ||
          event.environment_id === String(envId))),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: environmentVersionsKey(envId),
        exact: true,
      });
    },
  });

  return useQuery({
    queryKey: environmentVersionsKey(envId),
    queryFn: ({ signal }) =>
      isDesignEnvId(envId)
        ? readDesignAnswers(queryClient, envId).versions
        : getEnvironmentVersions(envId, { signal }),
    select: toVersions,
    enabled: isEnabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    retry: retryUnlessNotFound,
    refetchInterval: (query) => {
      const checking = awaitsCheck(query.state.data);
      const moving = !checking && awaitsMove(query.state.data);
      return fallbackRefetchInterval(query, {
        active: checking || moving,
        baseMs: checking ? PREFLIGHT_POLL_MS : MOVE_POLL_MS,
      });
    },
    meta: { errorHandled: true },
  });
}

/**
 * Whether the default pair can be locked now: its own read, since it plans
 * as the lock does and so costs more than the versions list.
 * @param {string | null | undefined} envId
 * @param {{ enabled?: boolean }} [options]
 */
export function useLockPreview(envId, { enabled = true } = {}) {
  return useQuery({
    queryKey: lockPreviewKey(envId),
    queryFn: ({ signal }) => getLockPreview(envId, { signal }),
    select: lockFromApi,
    enabled: Boolean(envId) && enabled,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

export function useVersionDiff(
  envId,
  piece,
  versionId,
  against,
  { enabled = true } = {},
) {
  return useQuery({
    queryKey: versionDiffKey(envId, piece, versionId, against),
    queryFn: ({ signal }) =>
      getVersionDiff(envId, piece, versionId, against, { signal }),
    enabled: Boolean(envId && piece && versionId) && enabled,
    // Picking another version to compare with keeps the last answer on screen
    // (isPlaceholderData) until the new one lands, instead of a blank flash.
    placeholderData: keepPreviousData,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

export function useSuiteMembers(envId, versionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: suiteMembersKey(envId, versionId),
    queryFn: ({ signal }) => getSuiteMembers(envId, versionId, { signal }),
    select: (data) => (Array.isArray(data) ? data : []),
    enabled: Boolean(envId && versionId) && enabled,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

/**
 * The run plan's scenario list: pages of the suite version's scenarios, searched and narrowed to a split on the
 * server; `total` counts every match.
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} versionId
 * @param {{
 *   search?: string,
 *   split?: string | null,
 *   picks?: VersionPicks | null,
 *   enabled?: boolean,
 * }} [options]
 * @returns {import("@tanstack/react-query").UseInfiniteQueryResult<
 *   import("@tanstack/react-query").InfiniteData<import("src/generated/api-contracts/api.schemas").HarnessSuiteMemberPageApi>,
 *   RequestError
 * >}
 */
export function useSuiteMembersPage(
  envId,
  versionId,
  { search = "", split = null, picks = {}, enabled = true } = {},
) {
  return useInfiniteQuery({
    queryKey: [
      ...suiteMembersKey(envId, versionId),
      "page",
      search,
      split,
      picks?.agent ?? null,
      picks?.environment ?? null,
    ],
    queryFn: ({ pageParam, signal }) =>
      getSuiteMembersPage(envId, versionId, {
        search,
        split,
        picks,
        cursor: pageParam,
        signal,
      }),
    initialPageParam: 0,
    getNextPageParam: (last) => last?.next ?? undefined,
    // A new search keeps the last answer on screen until its own lands.
    placeholderData: keepPreviousData,
    enabled: Boolean(envId && versionId) && enabled,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

/**
 * @param {string | null | undefined} envId
 * @param {VersionPicks | null | undefined} picks
 * @param {{
 *   enabled?: boolean,
 *   scenarioKeys?: string[] | null,
 *   excludeKeys?: string[] | null,
 *   split?: string | null,
 *   trials?: number | null,
 *   keepPrevious?: boolean,
 * }} [options]
 */
export function useRunPlan(
  envId,
  picks,
  {
    enabled = true,
    scenarioKeys = null,
    excludeKeys = null,
    split = null,
    trials = null,
    keepPrevious = false,
  } = {},
) {
  return useQuery({
    queryKey: runPlanKey(
      envId,
      picks,
      scenarioKeys,
      split,
      excludeKeys,
      trials,
    ),
    // As useReadiness: the last plan stays while a changed pick of scenarios is read.
    placeholderData: keepPrevious ? keepPreviousData : undefined,
    queryFn: ({ signal }) =>
      getRunPlan(envId, picks, scenarioKeys, split, excludeKeys, trials, {
        signal,
      }),
    enabled: Boolean(envId) && enabled,
    retry: retryServerFailures,
    meta: { errorHandled: true },
  });
}

const invalidateAgentVersionCaches = (queryClient) =>
  Promise.allSettled([
    queryClient.invalidateQueries({ queryKey: agentKeys.details }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allVersionLists }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allVersionReads }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allBuildPreflights }),
  ]);

// The versions (with the drafts) and what follows the defaults: the
// environment detail, the job and the scenarios. Keys are environment.js's and
// scenariosHooks.js's literals, which import this module.
export const refreshFollowers = (queryClient, envId) =>
  Promise.allSettled([
    queryClient.invalidateQueries({ queryKey: environmentVersionsKey(envId) }),
    queryClient.invalidateQueries({ queryKey: ["harness-environment", envId] }),
    queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) }),
    queryClient.invalidateQueries({ queryKey: ["harness-scenarios", envId] }),
    queryClient.invalidateQueries({ queryKey: ["harness-env-sources", envId] }),
    refreshEnvironmentViews(queryClient),
    queryClient.invalidateQueries({ queryKey: agentKeys.allVersionLists }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allVersionReads }),
  ]);

// Saving drafts promotes unsaved scenarios into a new saved version.
// Wait for active scenario queries to land fresh post-save rows BEFORE
// updating the cached version pill or invalidating drafts (which unmounts the
// review drawer), so the Scenarios table never paints stale "Unsaved · Save
// to run" / "0 of N can run" rows next to the saved toast and new version pill.
async function refreshAfterDraftSave(queryClient, envId, versions) {
  await queryClient.invalidateQueries({
    queryKey: ["harness-scenarios", envId],
  });
  if (versions) {
    queryClient.setQueryData(environmentVersionsKey(envId), versions);
  }
  queryClient.invalidateQueries({ queryKey: environmentVersionsKey(envId) });
  queryClient.invalidateQueries({ queryKey: ["harness-environment", envId] });
  queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
  queryClient.invalidateQueries({ queryKey: ["harness-env-sources", envId] });
  queryClient.invalidateQueries({
    queryKey: ["harness-evidence-imports", envId],
  });
  refreshEnvironmentViews(queryClient);
}

// The environment's readiness fix run; its outcome reads the fix's draft.
export const readinessFixKey = (envId) => ["harness-readiness-fix", envId];

// A draft keeps its id as it is edited, so its diff and members are asked
// again with the drafts.
export const refreshDrafts = (queryClient, envId) => {
  queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
  queryClient.invalidateQueries({ queryKey: readinessFixKey(envId) });
  queryClient.invalidateQueries({
    queryKey: [...environmentVersionsKey(envId), "diff"],
  });
  queryClient.invalidateQueries({
    queryKey: [...environmentVersionsKey(envId), "members"],
  });
};

// Make a version the default. The answer is every version, so it seeds the list;
// what follows the default is asked again too. An agent move that waits for its
// pairing to be checked answers 202 with the versions under `versions` and the
// check under `validation`. A conflict means the default moved elsewhere:
// refresh so the user picks again from what is current.
export function useMoveDefault(envId) {
  const queryClient = useQueryClient();
  const refresh = () => refreshFollowers(queryClient, envId);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ piece, versionId, expectedDefaultId }) =>
      moveDefault(envId, piece, versionId, expectedDefaultId),
    onSuccess: (data) => {
      const versions = data?.validation ? data.versions : data;
      if (versions) {
        queryClient.setQueryData(environmentVersionsKey(envId), versions);
      }
      refresh();
    },
    onError: (error) => {
      if (errorStatus(error) === 409 && error?.error === "version_conflict") {
        refresh();
      } else if (
        errorStatus(error) === 422 &&
        error?.error === "version_not_pickable"
      ) {
        // Discarded meanwhile: refresh the list so the action goes away.
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(envId),
        });
      }
    },
  });
}

// Lock or unlock a version. The answer is every version and locked version, so it seeds
// the list; the preview is asked again. A conflict or a refusal means what the user
// saw is out of date: refresh so the card shows the current state and its reason.
/**
 * @template Args
 * @param {string} envId
 * @param {(envId: string, args: Args) => Promise<import("src/generated/api-contracts/api.schemas").HarnessVersionsApi>} action
 */
const useLockAction = (envId, action) => {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {Args} */ args) => action(envId, args),
    onSuccess: async (data) => {
      await queryClient.cancelQueries({
        queryKey: environmentVersionsKey(envId),
        exact: true,
      });
      if (data) queryClient.setQueryData(environmentVersionsKey(envId), data);
      queryClient.invalidateQueries({
        queryKey: lockPreviewKey(envId),
        exact: true,
      });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
      invalidateRlTraining(queryClient, envId);
    },
    onError: (error) => {
      const status = errorStatus(error);
      if (!status || status >= 500) {
        // Lost response (network error or 5xx): refetch to reconcile server state.
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(envId),
          exact: true,
        });
        queryClient.invalidateQueries({
          queryKey: lockPreviewKey(envId),
          exact: true,
        });
        invalidateRlTraining(queryClient, envId);
        return;
      }
      const code = getApiErrorData(error).error;
      if (status === 409 && code === "version_conflict") {
        // Default pair moved underneath the user: refresh Overview followers too.
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(envId),
        });
        queryClient.invalidateQueries({
          queryKey: ["harness-environment", envId],
        });
        invalidateRlTraining(queryClient, envId);
        return;
      }
      if ([404, 409, 422].includes(status)) {
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(envId),
          exact: true,
        });
        queryClient.invalidateQueries({
          queryKey: lockPreviewKey(envId),
          exact: true,
        });
        invalidateRlTraining(queryClient, envId);
      }
    },
  });
};

/** @param {string} envId */
export const useLockVersion = (envId) => useLockAction(envId, lockVersion);

/** @param {string} envId */
export const useUnlockVersion = (envId) =>
  useLockAction(
    envId,
    (id, /** @type {{ lockedVersionId: string }} */ { lockedVersionId }) =>
      unlockVersion(id, lockedVersionId),
  );

// The agent version actions answer with every version: seed the list with it,
// then ask again for the queries nested under it.
const useAgentVersionAction = (envId, action) => {
  const queryClient = useQueryClient();
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: environmentVersionsKey(envId) });
    invalidateAgentVersionCaches(queryClient);
  };
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ versionId }) => action(envId, versionId),
    onSuccess: (data) => {
      if (data) queryClient.setQueryData(environmentVersionsKey(envId), data);
      refresh();
    },
    onError: (error) => {
      // The version changed meanwhile (discarded, made default, re-checked).
      if (errorStatus(error) === 422) refresh();
    },
  });
};

export const useDiscardAgentVersion = (envId) =>
  useAgentVersionAction(envId, discardAgentVersion);

export const useRetryAgentVersion = (envId) =>
  useAgentVersionAction(envId, retryAgentVersion);

const invalidateAgentChange = (queryClient, envId) => {
  queryClient.invalidateQueries({
    queryKey: environmentVersionsKey(envId),
  });
  queryClient.invalidateQueries({
    queryKey: ["harness-environment", envId],
  });
  queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
  queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
  queryClient.invalidateQueries({ queryKey: agentKeys.connected });
  invalidateAgentVersionCaches(queryClient);
};

// New credential values make the agent's next version, checked next; the
// versions list then polls until the check lands, and the environment detail
// and job are asked again for what follows it. Values only ride the request:
// the mutation is dropped from the cache once it settles.
export function useChangeCredentials(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    gcTime: 0,
    mutationFn: ({ values, files }) => changeCredentials(envId, values, files),
    onSuccess: () => invalidateAgentChange(queryClient, envId),
  });
}

// A new upload, prompt or settings make the agent's next version, checked
// next; as with credentials, the list then polls until the check lands.
export function useCreateAgentVersion(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (body) => createAgentVersion(envId, body),
    onSuccess: () => invalidateAgentChange(queryClient, envId),
  });
}

// A check that lands may have made its version the default: once no awaited
// check is pending any more, ask again for what follows the default.
export function useRefreshWhenChecked(envId, agentVersions) {
  const queryClient = useQueryClient();
  const pending = (agentVersions || []).some(awaitedCheck);
  // A move that waited on its check changes the default pair, so everything that follows it is read again.
  const moving = Boolean(movingAgent(agentVersions));
  const wasMoving = useRef(moving);
  const wasPending = useRef(pending);
  useEffect(() => {
    if (wasMoving.current && !moving) {
      refreshFollowers(queryClient, envId);
      queryClient.invalidateQueries({ queryKey: nudgesKey(envId) });
    }
    wasMoving.current = moving;
  }, [moving, envId, queryClient]);
  useEffect(() => {
    if (wasPending.current && !pending) {
      queryClient.invalidateQueries({
        queryKey: ["harness-environment", envId],
      });
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
      queryClient.invalidateQueries({ queryKey: nudgesKey(envId) });
      // The lock preview plans with the default agent's bundle.
      queryClient.invalidateQueries({ queryKey: lockPreviewKey(envId) });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      invalidateAgentVersionCaches(queryClient);
    }
    wasPending.current = pending;
  }, [pending, envId, queryClient]);
}

// The diff and summary of a suite nudge are keyed by contract paths, tool
// names and sub-goal keys, so their keys stay as the server wrote them.
// A landed rebuild's diffs are version diffs, read as VersionDiff reads them.
const VERBATIM_FACTS = new Set([
  "environment_diff",
  "environment_summary",
  "update",
  "draft_edits",
]);

const camelDeep = (value) => {
  if (Array.isArray(value)) return value.map(camelDeep);
  if (!value || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value).map(([key, inner]) => [
      camelCase(key),
      VERBATIM_FACTS.has(key) ? inner : camelDeep(inner),
    ]),
  );
};

// A nudge in camelCase. Its facts carry names, paths, statuses and counts
// only; the server never sends a value or a patch.
export const nudgeFromApi = (item = {}) => {
  const nudge = camelDeep(item);
  return { ...nudge, facts: nudge.facts || {} };
};

export const NUDGE_ACTIVE_STATES = new Set(["queued", "running"]);
const NUDGE_ACTIVE_POLL_MS = 5000;
const NUDGE_POLL_MS = 30000;

export const toNudges = (data) => {
  const list = (Array.isArray(data) ? data : []).map(nudgeFromApi);
  const pending = (target) =>
    list.find(
      (nudge) => nudge.target === target && nudge.state === "pending",
    ) || null;
  return {
    list,
    byId: Object.fromEntries(list.map((nudge) => [nudge.id, nudge])),
    pendingEnvironment: pending("environment"),
    pendingSuite: pending("suite"),
    // The queued or running rebuild; it holds the environment's drafts.
    active: list.find((nudge) => NUDGE_ACTIVE_STATES.has(nudge.state)) || null,
  };
};

export function useNudges(envId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId) && enabled;
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB) &&
      (event.environment_id === String(envId) ||
        event.job_id === String(envId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: nudgesKey(envId) });
    },
  });

  return useQuery({
    queryKey: nudgesKey(envId),
    queryFn: ({ signal }) => getNudges(envId, { signal }),
    select: toNudges,
    enabled: isEnabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    retry: retryUnlessNotFound,
    refetchInterval: (query) => {
      if (errorStatus(query.state.error) === 404) return false;
      const states = Array.isArray(query.state.data)
        ? query.state.data.map((item) => item?.state)
        : [];
      const hasActive = states.some((state) => NUDGE_ACTIVE_STATES.has(state));
      const baseMs = hasActive ? NUDGE_ACTIVE_POLL_MS : NUDGE_POLL_MS;
      // An open card is polled with the socket up too: its facts change with no
      // update, and a chat question that holds a queued rebuild sends none here.
      if (connected && (hasActive || states.includes("pending"))) return baseMs;
      return fallbackRefetchInterval(query, { active: true, baseMs });
    },
    meta: { errorHandled: true },
  });
}

const REFRESH_ON_CONFLICT = new Set(["nudge_closed", "change_kind_not_asked"]);

// Answer or stop a nudge. The nudge it answers with replaces its cached row;
// the run plan's warnings and the job's conversation follow it, so both are
// asked again. A nudge closed or already answered meanwhile refreshes the
// list so the card shows its state.
const useNudgeMutation = (envId, mutationFn) => {
  const queryClient = useQueryClient();
  const refreshNudges = () =>
    queryClient.invalidateQueries({ queryKey: nudgesKey(envId) });
  return useMutation({
    meta: { errorHandled: true },
    mutationFn,
    onSuccess: (data) => {
      if (data?.id) {
        queryClient.setQueryData(nudgesKey(envId), (prev) =>
          Array.isArray(prev)
            ? prev.map((item) => (item?.id === data.id ? data : item))
            : prev,
        );
      }
      refreshNudges();
      queryClient.invalidateQueries({
        queryKey: [...environmentVersionsKey(envId), "run-plan"],
      });
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
    },
    onError: (error) => {
      if (
        errorStatus(error) === 409 &&
        REFRESH_ON_CONFLICT.has(error?.error)
      ) {
        refreshNudges();
      }
    },
  });
};

// "yes" queues a rebuild, "no" skips. A change kind "policy" queues a
// rebuild and "fix" skips, recording the kind on the agent version.
export const useAnswerNudge = (envId) =>
  useNudgeMutation(envId, ({ nudgeId, answer, changeKind }) =>
    answerNudge(envId, nudgeId, { answer, changeKind }),
  );

// Stop a queued or running rebuild.
export const useStopNudge = (envId) =>
  useNudgeMutation(envId, ({ nudgeId }) => stopNudge(envId, nudgeId));

// The pieces that can hold unsaved changes, in the order they are saved.
export const DRAFT_PIECES = ["environment", "suite"];

// An unsaved draft: a version row plus what the save checks and the bar shows.
// `changes` holds counts only.
export const draftFromApi = (item = {}) => ({
  ...versionFromApi(item),
  stale: Boolean(item.stale),
  revision: item.revision ?? null,
  lastEditedBy: item.last_edited_by?.name || null,
  updatedAt: item.updated_at || null,
  parentLabel: item.parent_label || null,
  defaultLabel: item.default_label || null,
  changes: item.changes || {},
  // Oldest first. The design environment's stub drafts send none.
  handEdits: (item.hand_edits || []).map((edit) => ({
    id: edit.id,
    kind: edit.kind,
    op: edit.op,
    summary: edit.summary,
    at: edit.at,
    by: edit.by?.name ?? null,
  })),
});

/** @typedef {ReturnType<typeof draftFromApi>} VersionDraft */

export const toDrafts = (data = {}) => {
  /** @type {Record<"environment" | "suite", VersionDraft | null>} */
  const drafts = Object.fromEntries(
    DRAFT_PIECES.map((piece) => [
      piece,
      data?.[piece] ? draftFromApi(data[piece]) : null,
    ]),
  );
  const pieces = DRAFT_PIECES.filter((piece) => drafts[piece]);
  return {
    ...drafts,
    setAside: (Array.isArray(data?.set_aside) ? data.set_aside : []).map(
      draftFromApi,
    ),
    pieces,
    any: pieces.length > 0,
    stale: pieces.some((piece) => drafts[piece].stale),
    // Whether a Save must go through Validate; false from a server that doesn't send it, whose refusal then asks.
    validationRequired: data?.validation_required === true,
    // Where the validation of the reviewed changes stands, and what it built.
    validation: data?.validation
      ? {
          state: data.validation.state,
          affectedScenarios: data.validation.affected_scenarios ?? [],
          droppedScenarios: data.validation.dropped_scenarios ?? [],
          keptAsWrittenScenarios: (
            data.validation.kept_as_written_scenarios ?? []
          ).map((one) => ({
            key: one.key,
            warning: one.warning,
            warningText: one.warning_text,
          })),
          // Why it failed, when the server says.
          reason: data.validation.error?.message,
        }
      : null,
    candidates: data?.candidates
      ? {
          environmentVersionId: data.candidates.environment_version_id,
          suiteVersionId: data.candidates.suite_version_id,
        }
      : null,
  };
};

// How many more scenarios the unsaved changes hold than the saved count, which
// is what runs use; 0 when none wait or either count is unknown.
export const unsavedScenarioCount = (drafts, saved) => {
  const draft = drafts?.suite?.scenarioCount;
  return draft != null && saved != null ? Math.max(0, draft - saved) : 0;
};

// Polled only while a validation runs: the edits that change it (a chat turn, a
// Scenarios-tab edit, a save or discard) ask for it again.
export function useDrafts(envId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId) && enabled;
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    dedupeKey: draftsKey(envId),
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.CONVERSATION) &&
      (event.environment_id === String(envId) ||
        event.job_id === String(envId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
    },
  });

  return useQuery({
    queryKey: draftsKey(envId),
    queryFn: ({ signal }) =>
      isDesignEnvId(envId)
        ? readDesignAnswers(queryClient, envId).drafts
        : getDrafts(envId, { signal }),
    select: toDrafts,
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    retry: retryUnlessNotFound,
    // Only a running validation moves on its own.
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: query.state.data?.validation?.state === "validating",
        baseMs: MIN_FALLBACK_POLL_MS,
      }),
    meta: { errorHandled: true },
  });
}

// Under the drafts key, so every refresh of the drafts reads the review again.
export const draftReviewKey = (envId) => [...draftsKey(envId), "review"];

// What the open drafts change and the decisions taken on them.
export function useDraftReview(envId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: draftReviewKey(envId),
    queryFn: ({ signal }) =>
      isDesignEnvId(envId)
        ? readDesignAnswers(queryClient, envId).review
        : getDraftReview(envId, { signal }),
    staleTime: isDesignEnvId(envId) ? Infinity : 0,
    enabled: Boolean(envId) && enabled,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

// Accept or reject changes, one by `id`, a whole `kind`, or every undecided one with `remaining`.
// One at a time, so a slower answer can't overwrite a newer decision; the answer is the whole review.
export function useDecideChanges(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    scope: { id: `draft-review-${envId}` },
    meta: { errorHandled: true },
    mutationFn: async (vars) => {
      if (!isDesignEnvId(envId)) return decideReviewChanges(envId, vars);
      const current =
        queryClient.getQueryData(draftReviewKey(envId)) ??
        readDesignAnswers(queryClient, envId).review;
      const { withSampleDecisions } = await import("./_fixtures/draftReview");
      const updated = withSampleDecisions(current, vars.decisions);
      return {
        ...current,
        changes: updated.changes,
        counts: updated.counts,
        can_save: updated.can_save,
      };
    },
    onSuccess: (review) => {
      queryClient.setQueryData(draftReviewKey(envId), review);
      // A decision outdates any validation of the earlier set.
      if (!isDesignEnvId(envId))
        queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
    },
    onError: (error) => {
      if (isDesignEnvId(envId)) return;
      // The write may have landed even though the reply didn't; show what the server holds.
      queryClient.invalidateQueries({ queryKey: draftReviewKey(envId) });
      if (["draft_changed", "draft_busy"].includes(error?.error))
        queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
    },
  });
}

// Validate the reviewed drafts; the drafts read again carry its state.
export function useValidateDrafts(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (vars) => validateDrafts(envId, vars),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
      queryClient.invalidateQueries({ queryKey: draftReviewKey(envId) });
    },
  });
}

// Save the validated candidates. A click keeps its key while the same
// candidates are sent again after a failure the server may not have seen.
export function useSaveCandidates(envId) {
  const queryClient = useQueryClient();
  const pending = useRef(null);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (vars) => {
      const signature = JSON.stringify(vars.candidates);
      if (pending.current?.signature !== signature) {
        pending.current = { signature, key: harnessIdempotencyKey() };
      }
      return saveCandidates(envId, {
        ...vars,
        idempotencyKey: pending.current.key,
      });
    },
    onSuccess: async (data) => {
      pending.current = null;
      await refreshAfterDraftSave(queryClient, envId, data?.versions);
    },
    onError: (error) => {
      const status = errorStatus(error);
      if (status >= 400 && status < 500) pending.current = null;
      queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
    },
  });
}

const DRAFTS_REFRESH_CODES = new Set([
  "draft_stale",
  "draft_changed",
  "draft_not_found",
]);

// Save every open draft at once. A click keeps its key while the same drafts
// are sent again after a failure the server may not have seen; a refusal or
// other drafts mint a new one. The answer is every version, so it seeds the
// list; what follows the defaults is asked again.
export function useSaveDrafts(envId, { saveDesign } = {}) {
  const queryClient = useQueryClient();
  const pending = useRef(null);
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ drafts, reviewDigest, name }) => {
      if (isDesignEnvId(envId)) {
        const answers = saveDesign(name);
        queryClient.setQueryData(designAnswersKey(envId), answers);
        return { versions: answers.versions };
      }
      const body = drafts.map(({ piece, parentId, revision }) => ({
        piece,
        expected_parent_id: parentId ?? null,
        ...(revision != null ? { expected_revision: revision } : {}),
      }));
      // A changed name or digest is a different save, so it gets its own key.
      const signature = JSON.stringify([body, reviewDigest, name]);
      if (pending.current?.signature !== signature) {
        pending.current = { signature, key: harnessIdempotencyKey() };
      }
      return saveDrafts(envId, {
        drafts: body,
        idempotencyKey: pending.current.key,
        reviewDigest,
        name,
      });
    },
    onSuccess: async (data) => {
      pending.current = null;
      await refreshAfterDraftSave(queryClient, envId, data?.versions);
    },
    onError: (error) => {
      const status = errorStatus(error);
      if (status >= 400 && status < 500) pending.current = null;
      if (DRAFTS_REFRESH_CODES.has(error?.error)) {
        queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
      } else if (error?.error === "version_conflict") {
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(envId),
        });
      }
    },
  });
}

export function useActors(envId, { enabled = true } = {}) {
  return useQuery({
    queryKey: actorsKey(envId),
    queryFn: ({ signal }) => getActors(envId, { signal }),
    enabled: Boolean(envId) && enabled,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

export function useActorView(envId, actorId, { enabled = true } = {}) {
  return useQuery({
    queryKey: actorViewKey(envId, actorId),
    queryFn: ({ signal }) => getActorView(envId, actorId, { signal }),
    enabled: Boolean(envId && actorId) && enabled,
    retry: retryUnlessNotFound,
    meta: { errorHandled: true },
  });
}

export function useEditActor(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (change) => editActor(envId, change),
    onSuccess: (data) => {
      if (data) queryClient.setQueryData(actorsKey(envId), data);
      refreshDrafts(queryClient, envId);
    },
    onError: (error) => {
      if (DRAFTS_REFRESH_CODES.has(error?.error)) {
        queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
      }
    },
  });
}

export const ACTOR_CHECK_DELAY_MS = 400;

/**
 * Debounced `checkActor` on `request` (null asks nothing); `verdict` is null unless it answers exactly `request`.
 */
export function useActorCheck(envId, request) {
  const asked = request ? JSON.stringify(request) : null;
  const settled = useDebounce(asked, ACTOR_CHECK_DELAY_MS);
  const query = useQuery({
    queryKey: [...actorsKey(envId), "check", settled],
    queryFn: () => checkActor(envId, JSON.parse(settled)),
    enabled: Boolean(envId && settled),
    retry: retryServerFailures,
    meta: { errorHandled: true },
  });
  const current = Boolean(asked) && settled === asked && !query.isFetching;
  return {
    verdict: current && query.isSuccess ? query.data : null,
    pending: Boolean(asked) && !(current && (query.isSuccess || query.isError)),
    isError: current && query.isError,
    error: query.error,
    retry: () => query.refetch(),
  };
}

// `send` must answer with the cast.
function useCastChange(envId, send) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (change) => send(envId, change),
    onSuccess: (data) => {
      if (data) queryClient.setQueryData(actorsKey(envId), data);
      refreshDrafts(queryClient, envId);
    },
    onError: (error) => {
      if (DRAFTS_REFRESH_CODES.has(error?.error)) {
        queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
      }
    },
  });
}

// A stale hand edit or undo: the drafts are read again so the list and revision are current.
const HAND_EDIT_REFRESH_CODES = new Set([
  ...DRAFTS_REFRESH_CODES,
  "hand_edit_superseded",
  "hand_edit_not_found",
]);

// The answer is the drafts; the contract and tools the tabs show come from the environment detail.
function useDraftHandEdit(envId, send) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (edit) => send(envId, edit),
    onSuccess: (data) => {
      if (data) queryClient.setQueryData(draftsKey(envId), data);
      refreshDrafts(queryClient, envId);
      queryClient.invalidateQueries({
        queryKey: ["harness-environment", envId],
      });
    },
    onError: (error) => {
      if (HAND_EDIT_REFRESH_CODES.has(error?.error)) {
        queryClient.invalidateQueries({ queryKey: draftsKey(envId) });
      }
      if (error?.error === "hand_edit_target_not_found") {
        queryClient.invalidateQueries({
          queryKey: ["harness-environment", envId],
        });
      }
    },
  });
}

export const useHandEdit = (envId) => useDraftHandEdit(envId, handEdit);
export const useUndoHandEdit = (envId) => useDraftHandEdit(envId, undoHandEdit);

export const useSetActorLimits = (envId) =>
  useCastChange(envId, setActorLimits);
export const useUploadEnvironmentFile = (envId) =>
  useCastChange(envId, uploadEnvironmentFile);
export const useSetFileRole = (envId) => useCastChange(envId, setFileRole);
export const useAcceptUnresolved = (envId) =>
  useCastChange(envId, acceptUnresolved);

// Discard the given pieces' drafts, one request each. Whatever was discarded
// before a refusal is gone, so the drafts and what they overlay are asked
// again either way.
export function useDiscardDraft(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (pieces) => {
      for (const piece of pieces) {
        // eslint-disable-next-line no-await-in-loop
        await discardDraft(envId, piece);
      }
    },
    onSettled: () => refreshFollowers(queryClient, envId),
  });
}
