import { paths } from "src/routes/paths";

// Future AGI's Skills inside the Console. /dashboard/skills stays the one place
// skills are kept; the Console asks this page for them:
//
//   child  -> parent  embed.skills.list         {requestId, query?, pageSize?}
//   parent -> child   embed.skills.list.result  {requestId, ok: true, skills,
//                                                manageUrl}
//   child  -> parent  embed.skills.read         {requestId, skillId}
//   parent -> child   embed.skills.read.result  {requestId, ok: true, skill}
//
// A result that failed is {requestId, ok: false, error}, with error one of
// SKILLS_REFUSAL. A request without a usable requestId is no message: there is
// nothing to answer. Fields outside the lists above are ignored, so either side
// may add one before the other knows it.
//
// A listed skill is {id, slug, name, description, tags, labels: [{name,
// version}], updatedAt, version}; a read one is {id, slug, name, description,
// content, version, detailUrl}. content is the whole SKILL.md of that version.
// version is the one an agent gets by default: production, or the latest while
// nothing is in production. It is null for a skill that was never published,
// and reading that skill answers not_published. slug is the skill's name, which
// is unique in the workspace and already written as one. Both addresses are
// paths in Future AGI, for embed.navigate.
export const SKILLS_MESSAGE = Object.freeze({
  list: "embed.skills.list",
  listResult: "embed.skills.list.result",
  read: "embed.skills.read",
  readResult: "embed.skills.read.result",
});

export const SKILLS_REFUSAL = Object.freeze({
  invalidRequest: "invalid_request",
  notAllowed: "not_allowed",
  notFound: "not_found",
  notPublished: "not_published",
  unavailable: "unavailable",
});

export const SKILLS_LIMITS = Object.freeze({
  query: 200,
  pageSize: 25,
  maxPageSize: 100,
});

const REQUEST_ID = /^[A-Za-z0-9._:-]{1,128}$/;
export const PLATFORM_SKILL_ID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

const requestIdOf = (data, type) =>
  isRecord(data) &&
  data.type === type &&
  typeof data.requestId === "string" &&
  REQUEST_ID.test(data.requestId)
    ? data.requestId
    : null;

/**
 * The list request as {requestId, query, pageSize}, or null when it cannot be
 * answered. A page size outside 1-100 is brought inside it.
 */
export function readSkillsListRequest(data) {
  const requestId = requestIdOf(data, SKILLS_MESSAGE.list);
  if (!requestId) return null;
  const query =
    typeof data.query === "string"
      ? data.query.trim().slice(0, SKILLS_LIMITS.query)
      : "";
  const pageSize = Number.isInteger(data.pageSize)
    ? Math.min(Math.max(data.pageSize, 1), SKILLS_LIMITS.maxPageSize)
    : SKILLS_LIMITS.pageSize;
  return { requestId, query, pageSize };
}

/**
 * The read request as {requestId, skillId}, or null when it cannot be answered.
 * skillId is null when it is not a skill's id.
 */
export function readSkillReadRequest(data) {
  const requestId = requestIdOf(data, SKILLS_MESSAGE.read);
  if (!requestId) return null;
  const skillId =
    typeof data.skillId === "string" && PLATFORM_SKILL_ID.test(data.skillId)
      ? data.skillId
      : null;
  return { requestId, skillId };
}

/** The version an agent gets by default, or null when none is published. */
export const servedSkillVersion = (skill) =>
  skill.labels?.find((label) => label.name === "production")?.version ??
  skill.latestVersion ??
  null;

export const skillsListMessage = (requestId, skills) => ({
  type: SKILLS_MESSAGE.listResult,
  requestId,
  ok: true,
  skills: skills.map((skill) => ({
    id: skill.id,
    slug: skill.name,
    name: skill.name,
    description: skill.description ?? "",
    tags: skill.tags ?? [],
    labels: (skill.labels ?? []).map(({ name, version }) => ({
      name,
      version,
    })),
    updatedAt: skill.updatedAt ?? null,
    version: servedSkillVersion(skill),
  })),
  manageUrl: paths.dashboard.skills.root,
});

export const skillReadMessage = (requestId, { skill, version, content }) => ({
  type: SKILLS_MESSAGE.readResult,
  requestId,
  ok: true,
  skill: {
    id: skill.id,
    slug: skill.name,
    name: skill.name,
    description: skill.description ?? "",
    content,
    version,
    detailUrl: paths.dashboard.skills.detail(skill.id),
  },
});

/** The refusal of a list or a read. `type` is the result's own type. */
export const skillsRefusedMessage = (type, requestId, error) => ({
  type,
  requestId,
  ok: false,
  error,
});
