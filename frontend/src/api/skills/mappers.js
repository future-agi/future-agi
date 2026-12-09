export const mapActor = (value) =>
  value
    ? {
        id: value.id,
        name: value.name,
        ...(value.kind ? { kind: value.kind } : {}),
      }
    : null;
export const mapFile = (value) => ({
  path: value.path,
  sizeBytes: value.size_bytes,
  sha256: value.sha256,
  ...(value.token_estimate !== undefined
    ? { tokenEstimate: value.token_estimate }
    : {}),
  ...(value.content !== undefined ? { content: value.content } : {}),
});
export const mapLabel = (value) => ({
  name: value.name,
  version: value.version,
  versionId: value.version_id,
  updatedAt: value.updated_at,
  updatedBy: mapActor(value.updated_by),
  isProtected: value.is_protected,
  canMove: value.can_move,
  canRemove: value.can_remove,
  releaseRevision: value.release_revision,
});
export const mapChecks = (value) =>
  value
    ? {
        items: value.items || [],
        summary: value.summary || { errors: 0, warnings: 0, infos: 0 },
        tokens: {
          metadata: value.tokens?.metadata || 0,
          skillMd: value.tokens?.skill_md || 0,
          total: value.tokens?.total || 0,
        },
        frontmatter: value.frontmatter,
      }
    : null;
export const mapVersion = (value) =>
  value
    ? {
        id: value.id,
        number: value.number,
        digest: value.digest,
        note: value.note,
        createdAt: value.created_at,
        createdBy: mapActor(value.created_by),
        fileCount: value.file_count,
        totalBytes: value.total_bytes,
        labels: value.labels || [],
        source: value.source,
        ...(value.frontmatter !== undefined
          ? { frontmatter: value.frontmatter }
          : {}),
        ...(value.checks !== undefined
          ? { checks: mapChecks(value.checks) }
          : {}),
        ...(value.files !== undefined
          ? { files: value.files.map(mapFile) }
          : {}),
      }
    : null;
export const mapAttachedAgent = (value) => ({
  agentId: value.agent_id,
  agentName: value.agent_name,
  agentVersionId: value.agent_version_id,
  agentVersionNumber: value.agent_version_number,
  source: value.source ?? null,
  managedByEnvironment: Boolean(value.managed_by_environment),
  observeProject: value.observe_project
    ? { id: value.observe_project.id, name: value.observe_project.name }
    : null,
  selector: value.selector ?? {},
  selectorKind:
    value.selector_kind ?? (value.selector?.label ? "label" : "version"),
  label: value.label ?? null,
  resolvedVersionId: value.resolved_version_id ?? null,
  resolvedVersionNumber: value.resolved_version_number ?? null,
  display: value.display ?? "",
  attachedAt: value.attached_at ?? null,
});
export const mapSkill = (value) =>
  value
    ? {
        id: value.id,
        name: value.name,
        description: value.description,
        tags: value.tags || [],
        releaseRevision: value.release_revision,
        protectedLabelNames: value.protected_label_names || [],
        ...(value.permissions
          ? {
              permissions: {
                canManageLabelProtection:
                  value.permissions.can_manage_label_protection,
                canArchive: value.permissions.can_archive,
                canRunTests: value.permissions.can_run_tests,
              },
            }
          : {}),
        latestVersion: value.latest_version,
        labels: (value.labels || []).map(mapLabel),
        hasDraft: value.has_draft,
        updatedAt: value.updated_at,
        updatedBy: mapActor(value.updated_by),
        createdAt: value.created_at,
        fetches7d: value.fetches_7d,
        fileCount: value.file_count,
        usedBy: value.used_by ?? 0,
        ...(value.agents !== undefined
          ? { agents: (value.agents || []).map(mapAttachedAgent) }
          : {}),
        ...(value.source !== undefined ? { source: value.source } : {}),
        ...(value.created_by !== undefined
          ? { createdBy: mapActor(value.created_by) }
          : {}),
        ...(value.latest !== undefined
          ? { latest: mapVersion(value.latest) }
          : {}),
        ...(value.drafts !== undefined
          ? {
              drafts: value.drafts.map((draft) => ({
                user: mapActor(draft.user),
                updatedAt: draft.updated_at,
                baseVersion: draft.base_version,
                isMine: draft.is_mine,
              })),
            }
          : {}),
      }
    : null;
// A library row from a file-text search carries one match: the file, its
// version and a masked snippet. Nothing else from the match is kept.
export const mapSkillLibraryRow = (value) => {
  const [match] = Array.isArray(value.content_matches)
    ? value.content_matches
    : [];
  return {
    ...mapSkill(value),
    ...(match
      ? {
          contentMatches: [
            {
              path: match.path,
              version: match.version,
              snippet: match.snippet,
            },
          ],
        }
      : {}),
  };
};
export const mapPage = (value, mapper) => ({
  results: (value.results || []).map(mapper),
  count: value.count,
  page: value.page,
  pageSize: value.page_size,
  totalPages: value.total_pages,
  ...(value.stats
    ? {
        stats: {
          total: value.stats.total,
          inProduction: value.stats.in_production,
          fetches7d: value.stats.fetches_7d,
          myDrafts: value.stats.my_drafts,
        },
      }
    : {}),
});
// With content_search the server also counts the skills it could not search
// by file text; without it the field is absent.
export const mapSkillLibraryPage = (value) => ({
  ...mapPage(value, mapSkillLibraryRow),
  ...(Number.isInteger(value.content_search_withheld)
    ? { contentSearchWithheld: value.content_search_withheld }
    : {}),
});
export const mapDraft = (value) =>
  value
    ? {
        baseVersion: value.base_version,
        files: value.files,
        note: value.note,
        revision: value.revision,
        updatedAt: value.updated_at,
        source: value.source,
        recoveryDigest: value.recovery_digest,
      }
    : null;
const LIMIT_FIELDS = {
  max_tags: "MAX_TAGS",
  max_files: "MAX_FILES",
  max_file_bytes: "MAX_FILE_BYTES",
  max_version_bytes: "MAX_VERSION_BYTES",
  max_zip_bytes: "MAX_ZIP_BYTES",
  max_unzipped_bytes: "MAX_UNZIPPED_BYTES",
  max_import_skills: "MAX_IMPORT_SKILLS",
  max_loose_files: "MAX_LOOSE_FILES",
};
// Only the bounds the server reports, keyed like LIMITS; a missing or invalid one keeps its UI default.
export const mapSkillLimits = (value) =>
  Object.fromEntries(
    Object.entries(LIMIT_FIELDS)
      .filter(([field]) => Number.isInteger(value?.[field]) && value[field] > 0)
      .map(([field, key]) => [key, value[field]]),
  );
export const mapTemplate = (value) => ({
  id: value.id,
  name: value.name,
  title: value.title,
  description: value.description,
  tags: value.tags || [],
  files: (value.files || []).map(mapFile),
});
export const mapCompare = (value) => ({
  from: value.from,
  to: value.to,
  summary: value.summary,
  files: (value.files || []).map((file) => ({
    path: file.path,
    status: file.status,
    fromSha256: file.from_sha256,
    toSha256: file.to_sha256,
    ...(file.from_text !== undefined ? { fromText: file.from_text } : {}),
    ...(file.to_text !== undefined ? { toText: file.to_text } : {}),
  })),
});
// The recorded outcome of one label move; null until the evidence settled it.
export const mapConsequence = (value) =>
  value
    ? {
        outcome: value.outcome,
        verdict: value.verdict,
        windowHours: value.window_hours,
        windowComplete: value.window_complete,
        trigger: value.trigger ?? null,
        evidence: {
          beforeTraces: value.evidence?.before_traces ?? null,
          afterTraces: value.evidence?.after_traces ?? null,
          agents: value.evidence?.agents ?? null,
          truncated: Boolean(value.evidence?.truncated),
        },
        evaluatedAt: value.evaluated_at,
      }
    : null;
export const mapLabelEvent = (value) => ({
  eventId: value.event_id,
  label: value.label,
  fromVersion: value.from_version,
  toVersion: value.to_version,
  actor: mapActor(value.actor),
  releaseRevision: value.release_revision,
  note: value.note,
  createdAt: value.created_at,
  consequence: mapConsequence(value.consequence),
});
export const mapUsage = (value) => ({
  days: value.days,
  total: value.total,
  byDay: value.by_day || [],
  byChannel: value.by_channel,
  byVersion: (value.by_version || []).map(({ version, count, last_at }) => ({
    version,
    count,
    lastAt: last_at,
  })),
  consumers: (value.consumers || []).map(
    ({ label, channel, count, last_at, sdk_version }) => ({
      label,
      channel,
      count,
      lastAt: last_at,
      sdkVersion: sdk_version ?? null,
    }),
  ),
  lastFetchedAt: value.last_fetched_at,
  // All time, not the window. Null: never fetched. Undefined: an older server didn't say.
  firstFetchedOn: value.first_fetched_on,
});
export const mapPublish = (value) => ({
  releaseRevision: value.release_revision,
  evidence: value.evidence
    ? {
        runId: value.evidence.run_id,
        validity: value.evidence.validity,
        currentness: {
          content: value.evidence.currentness.content,
          baseline: value.evidence.currentness.baseline,
          suite: value.evidence.currentness.suite,
          competitors: value.evidence.currentness.competitors,
          payloadAvailable: value.evidence.currentness.payload_available,
        },
      }
    : null,
  version: mapVersion(value.version),
  unchanged: value.unchanged,
  checks: mapChecks(value.checks),
  ...(value.skill ? { skill: mapSkill(value.skill) } : {}),
});
const mapImportBundle = (value) => ({
  key: value.key,
  root: value.root,
  name: value.name,
  fileCount: value.file_count,
  totalBytes: value.total_bytes,
  status: value.status,
  skillId: value.skill_id,
  latestVersion: value.latest_version,
  checks: mapChecks(value.checks),
});
export const mapImportPreview = (value) => ({
  bundles: (value.bundles || []).map(mapImportBundle),
  rejected: value.rejected || [],
  skipped: value.skipped || [],
});
const mapImported = (value) => ({
  ...value,
  ...(value.skill_id !== undefined ? { skillId: value.skill_id } : {}),
  ...(value.version_id !== undefined ? { versionId: value.version_id } : {}),
});
export const mapImportResult = (value) => ({
  created: (value.created || []).map(mapImported),
  updated: (value.updated || []).map(mapImported),
  unchanged: (value.unchanged || []).map(mapImported),
  failed: value.failed || [],
});
