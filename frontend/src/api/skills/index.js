import { useQuery } from "@tanstack/react-query";
import { saveAs } from "file-saver";
import axios, { endpoints as appEndpoints } from "src/utils/axios";
import {
  buildConnectedAgentsParams,
  mapConnectedAgent,
} from "src/api/agents/connectedAgents";
import { apiPath, isContractedApiPath } from "src/api/contracts/api-surface";
import { endpoints } from "./endpoints";
import { skillsKeys } from "./keys";
import {
  useSkillV11Scope,
  useSkillV11Query,
  useSkillV11Mutation,
  idempotencyHeaders,
} from "./testing";
import {
  mapSkill,
  mapPage,
  mapTemplate,
  mapSkillLimits,
  mapVersion,
  mapCompare,
  mapLabel,
  mapLabelEvent,
  mapDraft,
  mapUsage,
  mapPublish,
  mapChecks,
  mapImportPreview,
  mapImportResult,
  mapSkillLibraryPage,
} from "./mappers";

export { skillsKeys } from "./keys";
export { endpoints } from "./endpoints";
export * from "./testing";
export * from "./assist";
export * from "./github";
export * from "./governance";
export * from "./adoption";
export {
  useContextCredentials,
  useIssueContextCredential,
  useRevokeContextCredential,
  resolveContext,
  readContextManifestPage,
  readContextFileChunk,
  checkContextAccess,
} from "./contexts";
export {
  useContexts,
  useContextDetail,
  useContextDraft,
  useCreateContext,
  useStartContextDraft,
  useSaveContextDraft,
  useDiscardContextDraft,
  usePreviewContextDependencies,
  useApplyContextDependencies,
} from "./context-authoring";
export {
  useDraftCheckpoints,
  useCheckpointDraft,
  useDeleteDraftCheckpoint,
} from "./r3-intake";
export { useSkillsSpendPolicy, useUpdateSkillsSpendPolicy } from "./r3-spend";
export {
  useContextBindings,
  useCreateContextBinding,
  useUpdateContextBinding,
  useRetireContextBinding,
  useVersionSafety,
  useSetVersionSafety,
} from "./context-consumers";
export { mapReleasePacket, pointerTransitionInput } from "./r3-review";
export {
  humanAnnotationInput,
  mapHumanAnnotation,
  nativeSelectionInput,
  mapNativeSelection,
} from "./r3-cases";
export const getSkillErrorCode = (error) =>
  error?.response?.data?.code || error?.code;
const result = (response) => response.data.result;
const pageParams = ({ pageSize, ...params } = {}) => ({
  ...params,
  ...(pageSize != null ? { page_size: pageSize } : {}),
});

function useSkillsQuery(queryKey, url, mapper, params, enabled = true) {
  return useSkillV11Query({
    parts: ["legacy", ...queryKey.slice(1)],
    url,
    mapper,
    params,
    enabled,
  });
}

// The library's evidence filters, as hook option -> request body field. Each
// travels only when set, since the server rejects an empty value; a check (an
// on/off filter) travels as true.
const EVIDENCE_CHECKS = new Map([
  ["latestTestFailed", "latest_test_failed"],
  ["regressedAfterLastLabelMove", "regressed_after_last_label_move"],
]);
const EVIDENCE_VALUES = new Map([
  ["contentSearch", "content_search"],
  ["noRuntimeLoadDays", "no_runtime_load_days"],
  ["usedByAgentId", "used_by_agent_id"],
]);
const withoutEvidence = (options) =>
  Object.fromEntries(
    Object.entries(options).filter(
      ([name]) => !EVIDENCE_CHECKS.has(name) && !EVIDENCE_VALUES.has(name),
    ),
  );
const evidenceParams = (options) => {
  const sent = {};
  for (const [option, param] of EVIDENCE_CHECKS) {
    if (options[option]) sent[param] = true;
  }
  for (const [option, param] of EVIDENCE_VALUES) {
    if (options[option]) sent[param] = options[option];
  }
  return sent;
};

// Tag and label each take one value or a list, and a skill matches any of
// them. Each travels in the search body as a list of its values with text, or
// not at all when it has none.
const valueLists = (lists) =>
  Object.fromEntries(
    Object.entries(lists)
      .map(([name, value]) => [
        name,
        [value ?? []]
          .flat()
          .filter((item) => typeof item === "string" && item !== ""),
      ])
      .filter(([, values]) => values.length),
  );

// The library request body. Frontmatter fields travel only with a key; the
// server rejects an op or value alone.
const listBody = ({
  frontmatterKey,
  frontmatterOp,
  frontmatterValue,
  tag,
  label,
  ...params
} = {}) => ({
  ...pageParams(withoutEvidence(params)),
  ...valueLists({ tag, label }),
  ...evidenceParams(params),
  ...(frontmatterKey
    ? {
        frontmatter_key: frontmatterKey,
        ...(frontmatterOp ? { frontmatter_op: frontmatterOp } : {}),
        ...(frontmatterValue ? { frontmatter_value: frontmatterValue } : {}),
      }
    : {}),
});

/**
 * One page of the library, read once. Every read of it is a POST to
 * /model-hub/skills/search/ with all of its fields in the JSON body, so text
 * typed into a search box never enters a URL. There is one path: no GET, with
 * or without text.
 * @param {object} params  as useSkillsList takes them
 * @param {{ signal?: AbortSignal, headers?: object }} config
 */
export async function searchSkills(params, { signal, headers }) {
  const response = await axios.post(endpoints.search(), listBody(params), {
    signal,
    headers,
  });
  return mapSkillLibraryPage(result(response));
}

/** One skill, read once, outside the query cache. */
export async function readSkillSummary(id, { signal, headers }) {
  const response = await axios.get(endpoints.detail(id), { signal, headers });
  return mapSkill(result(response));
}

/** One version of a skill, read once, outside the query cache. */
export async function readSkillVersion(id, number, { signal, headers }) {
  const response = await axios.get(endpoints.version(id, number), {
    signal,
    headers,
  });
  return mapVersion(result(response));
}

// The library list. While a new search, filter or page loads, the rows on
// screen stay (the table dims them) instead of giving way to a skeleton.
export function useSkillsList(params = {}) {
  return useSkillV11Query({
    parts: ["legacy", ...skillsKeys.list(params).slice(1)],
    load: (config) => searchSkills(params, config),
    keepPrevious: true,
  });
}

const AGENT_SUGGESTIONS = 100;
// The agent list is paginated rather than wrapped like the Skills API, so the
// library reads it with its own loader.
const readAgentPage = async (config) => {
  const response = await axios.get(appEndpoints.agentDefinitions.list, config);
  return (response.data.results ?? []).map(mapConnectedAgent);
};

// Options for the library's Used by filter: the first 100 agents, read under
// the Skills scope, so switching the organization, workspace or user never
// shows the previous scope's agents. `search` narrows them by name.
export function useLibraryAgents(search, enabled) {
  const params = buildConnectedAgentsParams({
    page: 0,
    pageSize: AGENT_SUGGESTIONS,
    search,
  });
  const parts = ["library-agents", params];
  return useSkillV11Query({ parts, params, enabled, load: readAgentPage });
}
export function useSkill(id) {
  return useSkillsQuery(
    skillsKeys.detail(id),
    () => endpoints.detail(id),
    mapSkill,
    undefined,
    Boolean(id),
  );
}
export function useSkillTemplates() {
  return useSkillsQuery(skillsKeys.templates(), endpoints.templates, (data) =>
    data.map(mapTemplate),
  );
}
// The server's configured SKILLS_MAX_* bounds. Off until the generated contract has the route,
// so a server without it leaves every screen on the LIMITS defaults.
export function useSkillsLimits() {
  return useSkillsQuery(
    skillsKeys.limits(),
    endpoints.limits,
    mapSkillLimits,
    undefined,
    isContractedApiPath("/model-hub/skills/limits/"),
  );
}
export function useSkillVersions(id, params = {}) {
  return useSkillsQuery(
    skillsKeys.versions(id, params),
    () => endpoints.versions(id),
    (data) => mapPage(data, mapVersion),
    pageParams(params),
    Boolean(id),
  );
}
export function useSkillVersion(id, number) {
  return useSkillsQuery(
    skillsKeys.version(id, number),
    () => endpoints.version(id, number),
    mapVersion,
    undefined,
    Boolean(id && number),
  );
}

// The file endpoint is character-offset based, with a UTF-8 byte cap per chunk.
// Keep one cancellation signal for the entire read and reject non-progressing
// or mismatched chunks rather than displaying silently incomplete instructions.
export async function readSkillFile(id, number, path, signal, headers) {
  let offset = 0;
  let first;
  const chunks = [];
  for (;;) {
    const chunk = result(
      await axios.get(endpoints.file(id, number), {
        params: { path, offset },
        signal,
        ...(headers ? { headers } : {}),
      }),
    );
    first ||= chunk;
    if (
      chunk.path !== path ||
      chunk.offset !== offset ||
      chunk.sha256 !== first.sha256 ||
      chunk.total_chars !== first.total_chars ||
      chunk.size_bytes !== first.size_bytes ||
      typeof chunk.text !== "string"
    ) {
      throw new Error(
        "The file changed or returned an invalid chunk. Reload the file.",
      );
    }
    chunks.push(chunk.text);
    // Python offsets count Unicode code points, not JavaScript UTF-16 units.
    const end = offset + Array.from(chunk.text).length;
    if (chunk.eof) {
      if (chunk.next_offset !== null || end !== chunk.total_chars)
        throw new Error("The file response is incomplete.");
      break;
    }
    if (chunk.next_offset !== end || end <= offset || end > chunk.total_chars)
      throw new Error("The file response did not advance.");
    offset = chunk.next_offset;
  }
  return {
    path,
    text: chunks.join(""),
    sha256: first.sha256,
    sizeBytes: first.size_bytes,
  };
}
export function useSkillFile(id, number, path) {
  const access = useSkillV11Scope();
  return useQuery({
    queryKey: skillsKeys.v11(
      access.scope,
      "legacy",
      ...skillsKeys.file(id, number, path).slice(1),
    ),
    queryFn: async ({ signal }) => {
      const file = await readSkillFile(
        id,
        number,
        path,
        signal,
        access.headers,
      );
      if (signal.aborted || access.queryIdentity.current !== access.identity)
        throw new Error("The Skills scope changed.");
      return file;
    },
    enabled: access.enabled && Boolean(id && number && path),
    meta: { errorHandled: true },
  });
}
export function useSkillCompare(id, from, to) {
  return useSkillsQuery(
    skillsKeys.compare(id, from, to),
    () => endpoints.compare(id),
    mapCompare,
    { from, to },
    Boolean(id && from != null && to != null),
  );
}
export function useSkillLabels(id) {
  return useSkillsQuery(
    skillsKeys.labels(id),
    () => endpoints.labels(id),
    (data) => data.map(mapLabel),
    undefined,
    Boolean(id),
  );
}
export function useSkillLabelHistory(id, label) {
  return useSkillsQuery(
    skillsKeys.labelHistory(id, label),
    () => endpoints.labelHistory(id),
    (data) => mapPage(data, mapLabelEvent),
    { label },
    Boolean(id),
  );
}
export function useSkillDraft(id) {
  const access = useSkillV11Scope();
  return useQuery({
    queryKey: skillsKeys.v11(
      access.scope,
      "legacy",
      ...skillsKeys.draft(id).slice(1),
    ),
    enabled: access.enabled && Boolean(id),
    retry: false,
    meta: { errorHandled: true },
    queryFn: async ({ signal }) => {
      try {
        const response = await axios.get(endpoints.draft(id), {
          signal,
          headers: access.headers,
        });
        if (signal.aborted || access.queryIdentity.current !== access.identity)
          throw new Error("The Skills scope changed.");
        return mapDraft(result(response));
      } catch (error) {
        if (
          !signal.aborted &&
          access.queryIdentity.current === access.identity &&
          getSkillErrorCode(error) === "draft_not_found"
        )
          return null;
        throw error;
      }
    },
  });
}
// Fetch counts for a skill or an agent context. Both kinds share one usage route
// (SKILLS-API-REVIEW: shared projections, not a route per screen); a context names
// its kind, and the server resolves it only as a context in the caller's workspace.
export function useSkillUsage(id, days, kind = "skill") {
  return useSkillsQuery(
    skillsKeys.usage(id, days, kind),
    () => endpoints.usage(id),
    mapUsage,
    kind === "skill" ? { days } : { days, kind },
    Boolean(id),
  );
}

// Invalidate only this principal's affected feature resources. Published file
// keys are immutable and never invalidated by a draft save or label movement.
const evidenceParts = (id) =>
  ["evidence", "run", "runs"].map((part) => [id, part]);
const draftKeys = (id) => [
  ["skills", "list"],
  skillsKeys.detail(id),
  skillsKeys.draft(id),
  ["skills", id, "compare"],
];
const releaseKeys = (id) => [
  ...draftKeys(id),
  ["skills", id, "versions"],
  ["skills", id, "version"],
  skillsKeys.labels(id),
  ["skills", id, "labelHistory"],
];
const refreshReleaseOnError = (id) => (error) =>
  [
    "draft_conflict",
    "draft_not_found",
    "candidate_changed",
    "label_conflict",
    "release_conflict",
    "release_precondition_required",
    "protected_label_forbidden",
    "evidence_mismatch",
    "evidence_expired",
    "evidence_share_required",
  ].includes(getSkillErrorCode(error))
    ? [
        ...evidenceParts(id),
        [id, "protection"],
        ...releaseKeys(id).map((key) => ["legacy", ...key.slice(1)]),
      ]
    : [];
const releaseInput = ({
  expectedDigest,
  expectedReleaseRevision,
  evidenceRunId,
}) => ({
  ...(expectedDigest !== undefined ? { expected_digest: expectedDigest } : {}),
  ...(expectedReleaseRevision !== undefined
    ? { expected_release_revision: expectedReleaseRevision }
    : {}),
  ...(evidenceRunId ? { evidence_run_id: evidenceRunId } : {}),
});
export function useCreateSkill() {
  return useSkillV11Mutation({
    send: async ({ templateId, ...input }, config) =>
      mapSkill(
        result(
          await axios.post(
            endpoints.list(),
            { ...input, ...(templateId ? { template_id: templateId } : {}) },
            config,
          ),
        ),
      ),
    invalidateLegacy: (skill) => draftKeys(skill.id),
  });
}
export function useUpdateSkillTags(id) {
  return useSkillV11Mutation({
    send: async ({ tags }, config) =>
      mapSkill(
        result(await axios.patch(endpoints.detail(id), { tags }, config)),
      ),
    invalidateLegacy: () => [["skills", "list"], skillsKeys.detail(id)],
  });
}
export function useArchiveSkill() {
  return useSkillV11Mutation({
    send: async (input, config) => {
      const { id, expectedReleaseRevision } =
        typeof input === "string" ? { id: input } : input;
      await axios.delete(endpoints.detail(id), {
        ...config,
        data: releaseInput({ expectedReleaseRevision }),
      });
      return id;
    },
    invalidate: (id) => [[id]],
    invalidateLegacy: (id) => releaseKeys(id),
  });
}
export function useSetSkillLabel(id) {
  return useSkillV11Mutation({
    send: async (
      {
        label,
        version,
        expectedVersion,
        note,
        requireNoteWithoutEvidence,
        ...release
      },
      config,
    ) =>
      mapLabel(
        result(
          await axios.put(
            endpoints.label(id, label),
            {
              version,
              note,
              ...(expectedVersion !== undefined
                ? { expected_version: expectedVersion }
                : {}),
              ...(requireNoteWithoutEvidence
                ? { require_note_without_evidence: true }
                : {}),
              ...releaseInput(release),
            },
            config,
          ),
        ),
      ),
    invalidate: () => [
      ...evidenceParts(id),
      [id, "adoption"],
      [id, "protection"],
      [id, "runtimeComparison"],
    ],
    invalidateLegacy: () => releaseKeys(id),
    refreshOnError: refreshReleaseOnError(id),
  });
}
export function useRemoveSkillLabel(id) {
  return useSkillV11Mutation({
    send: async (
      { label, expectedVersion, expectedReleaseRevision },
      config,
    ) => {
      await axios.delete(endpoints.label(id, label), {
        ...config,
        data: {
          ...(expectedVersion !== undefined
            ? { expected_version: expectedVersion }
            : {}),
          ...releaseInput({ expectedReleaseRevision }),
        },
      });
    },
    invalidate: () => [
      ...evidenceParts(id),
      [id, "adoption"],
      [id, "protection"],
      [id, "runtimeComparison"],
    ],
    invalidateLegacy: () => releaseKeys(id),
    refreshOnError: refreshReleaseOnError(id),
  });
}
export function useSaveSkillDraft(id) {
  return useSkillV11Mutation({
    send: async ({ files, note, baseVersion, revision }, config) =>
      mapDraft(
        result(
          await axios.put(
            endpoints.draft(id),
            { files, note, base_version: baseVersion, revision },
            config,
          ),
        ),
      ),
    writeLegacy: (draft) => [[skillsKeys.draft(id), draft]],
    invalidate: () => evidenceParts(id),
    invalidateLegacy: () => draftKeys(id).filter((key) => key[2] !== "draft"),
  });
}
export function useDiscardSkillDraft(id) {
  // The revision is the draft compare-and-swap: a stale tab gets draft_conflict instead of erasing newer content.
  return useSkillV11Mutation({
    send: async ({ revision }, config) => {
      await axios.delete(endpoints.draft(id), {
        ...config,
        params: { revision },
        data: {},
      });
    },
    invalidate: () => evidenceParts(id),
    invalidateLegacy: () => draftKeys(id),
  });
}
export function usePublishSkillDraft(id) {
  return useSkillV11Mutation({
    send: async (
      { note, labels, acknowledgeWarnings, force, revision, ...release },
      config,
    ) =>
      mapPublish(
        result(
          await axios.post(
            endpoints.publishDraft(id),
            {
              note,
              labels,
              acknowledge_warnings: acknowledgeWarnings,
              force,
              revision,
              ...releaseInput(release),
            },
            config,
          ),
        ),
      ),
    invalidate: () => [
      ...evidenceParts(id),
      [id, "source"],
      [id, "adoption"],
      [id, "protection"],
      [id, "runtimeComparison"],
    ],
    invalidateLegacy: () => releaseKeys(id),
    refreshOnError: refreshReleaseOnError(id),
  });
}
export function useRestoreSkillVersion(id) {
  return useSkillV11Mutation({
    send: async ({ number, note }, config) =>
      mapPublish(
        result(
          await axios.post(endpoints.restore(id, number), { note }, config),
        ),
      ),
    invalidate: () => [...evidenceParts(id), [id, "source"]],
    invalidateLegacy: () => releaseKeys(id),
  });
}
export function useRunSkillChecks() {
  return useSkillV11Mutation({
    send: async (input, config) =>
      mapChecks(result(await axios.post(endpoints.checks(), input, config))),
  });
}
export function useImportPreview() {
  return useSkillV11Mutation({
    send: async (form, config) =>
      mapImportPreview(
        result(await axios.post(endpoints.importPreview(), form, config)),
      ),
  });
}
export function useImportSkills() {
  return useSkillV11Mutation({
    send: async (form, config) =>
      mapImportResult(
        result(await axios.post(endpoints.import(), form, config)),
      ),
    invalidate: (value) =>
      [...value.created, ...value.updated, ...value.unchanged].flatMap(
        (item) =>
          item.skillId
            ? [
                ...evidenceParts(item.skillId),
                [item.skillId, "adoption"],
                [item.skillId, "protection"],
              ]
            : [],
      ),
    invalidateLegacy: (value) => [
      ["skills", "list"],
      ...[...value.created, ...value.updated, ...value.unchanged].flatMap(
        (item) => (item.skillId ? releaseKeys(item.skillId) : []),
      ),
    ],
  });
}

async function download(url, params) {
  const response = await axios.get(url, { params, responseType: "blob" });
  saveAs(response.data, "futureagi-skills.zip");
  return response.data;
}
export function downloadSkillsZip({ names = [], tag, label, version }) {
  if (label && version != null)
    throw new Error("Choose a label or a version, not both.");
  if (version != null && (names.length !== 1 || tag))
    throw new Error("A pinned version requires exactly one skill.");
  return download(endpoints.download(), {
    names: names.length ? names.join(",") : undefined,
    tag,
    ...(version != null ? { version } : { label: label || "production" }),
  });
}
export function downloadVersionZip(id, number) {
  return download(endpoints.versionDownload(id, number));
}

// Archived skills (A8). Admin-only list, a fresh consequence review per restore, and an idempotent restore.
// Every call sits behind archivedSkillsReady(): until the backend contract exists, nothing here renders or runs.
export const archivedSkillsReady = () =>
  isContractedApiPath("/model-hub/skills/archived/");
const archivedList = () => apiPath("/model-hub/skills/archived/");
const restoreReviewPath = (resource_id) =>
  apiPath("/model-hub/skills/archived/{resource_id}/restore-review/", {
    resource_id,
  });
const restorePath = (resource_id) =>
  apiPath("/model-hub/skills/archived/{resource_id}/restore/", { resource_id });
export const RESTORE_NAME_TAKEN =
  "A live skill already uses this name. Rename or archive that skill first.";
const mapArchivedSkill = (value) => ({
  ...mapSkill(value),
  archivedAt: value.archived_at ?? null,
  labels: (value.labels || []).map((label) => ({
    name: label.name,
    version: label.version,
  })),
});
export function useArchivedSkills({ page = 1, pageSize = 25 } = {}) {
  return useSkillV11Query({
    parts: ["legacy", "archived", page, pageSize],
    url: archivedList,
    params: { page, page_size: pageSize },
    mapper: (data) => mapPage(data, mapArchivedSkill),
    enabled: archivedSkillsReady(),
  });
}
// The review is read fresh on every Restore click and mapped to the shape ContextSafetyDialog reviews.
export async function loadRestoreReview(id, config) {
  const data = result(await axios.get(restoreReviewPath(id), config));
  const taken = data.name_collision === true;
  return {
    subjectId: data.resource.id,
    releaseRevision: data.resource.release_revision,
    reviewFingerprint: data.review_fingerprint,
    labels: (data.retained_labels || []).map((label) => ({
      name: label.name,
      version: label.version,
      isProtected: label.is_protected,
    })),
    blocked: taken,
    blockers: taken ? [RESTORE_NAME_TAKEN] : [],
  };
}
// Reads under the scope that was current when Restore was clicked, and drops the answer if the workspace changed meanwhile.
export function useRestoreReviewLoader() {
  const access = useSkillV11Scope();
  return async (id) => {
    const review = await loadRestoreReview(id, { headers: access.headers });
    if (access.current.current !== access.identity)
      throw new Error("The Skills scope changed.");
    return review;
  };
}
// The key comes from useAuthoringOperation().run options and is reused by its retry, so an uncertain send replays one operation.
export function useRestoreArchivedSkill() {
  return useSkillV11Mutation({
    send: async (
      {
        id,
        expectedReleaseRevision,
        expectedReviewFingerprint,
        note = "",
        idempotencyKey,
      },
      config,
    ) =>
      mapSkill(
        result(
          await axios.post(
            restorePath(id),
            {
              expected_release_revision: expectedReleaseRevision,
              expected_review_fingerprint: expectedReviewFingerprint,
              note,
            },
            {
              ...config,
              headers: {
                ...config.headers,
                ...idempotencyHeaders(idempotencyKey),
              },
            },
          ),
        ),
      ),
    invalidate: (skill) => [[skill.id]],
    invalidateLegacy: (skill) => [
      ["skills", "archived"],
      ["skills", "list"],
      skillsKeys.detail(skill.id),
    ],
  });
}
