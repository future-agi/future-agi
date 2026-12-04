/*
  Derived facts the Skills library and a skill's page share: discovery tags,
  what agents loaded in the last 7 days, the activity feed, the contexts that
  link a skill, and the install lines. All read-only over the saved library.
*/
import { skillRuntimeOf } from "../_mock/skills";
import { resolveRef, usedByOf } from "../_mock/skillLibrary";

const TAG_SEED = {
  "lib-escalate-to-human": ["support", "handoff"],
  "lib-refund-policy": ["payments", "policy"],
  "lib-identity-check": ["security"],
};
const hash = (str) => {
  let h = 2166136261;
  for (let i = 0; i < str.length; i += 1)
    h = Math.imul(h ^ str.charCodeAt(i), 16777619);
  return h >>> 0;
};
const slug = (name) =>
  String(name || "agent")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "");

/** Discovery tags (not labels): saved ones, the seed's, else the owner's team. */
export const tagsOf = (skill) =>
  skill.tagList ||
  TAG_SEED[skill.id] ||
  [slug(String(skill.owner || "").split(" ")[0])].filter(Boolean);

/**
 * Which agents loaded which version in the last 7 days. An agent whose
 * runtime reports each skill it loads is Observed; any other attached agent
 * is Unknown and has no count.
 */
export const loadsOf = (skill, settings, agents) =>
  usedByOf(skill.id, settings).map(({ agentKey, ref }) => {
    const agent = agents.find((a) => a.key === agentKey);
    const observed = !!skillRuntimeOf(agent).observed;
    const h = hash(`${skill.id}:${agentKey}`);
    return {
      agentKey,
      name: agent?.name || "An agent",
      ref,
      v: resolveRef(skill, ref),
      observed,
      loads: observed ? 6 + (h % 60) : null,
      lastDays: observed ? h % 4 : null,
    };
  });

/** "42 loads" when any attached agent reports its loads; Unknown otherwise. */
export const loadedLine = (rows) => {
  if (!rows.length) return { text: "—", muted: true };
  const seen = rows.filter((r) => r.observed);
  if (!seen.length) return { text: "Unknown", muted: true };
  const n = seen.reduce((sum, r) => sum + r.loads, 0);
  return { text: `${n} ${n === 1 ? "load" : "loads"}`, muted: false };
};

/** Label moves and new versions, newest first. */
export const activityOf = (skill) =>
  [
    ...skill.versions.map((x) => ({
      key: `v${x.v}`,
      at: x.at,
      by: x.by,
      text: `Published v${x.v}`,
      note: x.note,
    })),
    ...(skill.promotions || []).map((p, i) => ({
      key: `p${i}`,
      at: p.at,
      by: p.by,
      text: `Moved ${p.tag || "production"} to v${p.v}`,
      note: p.reason ? `Untested: ${p.reason}` : null,
    })),
  ].sort((a, b) => new Date(b.at) - new Date(a.at));

/** Agent contexts that link this skill, with how each one takes it. */
export const linkedContextsOf = (skill, contexts, settings) =>
  contexts
    .filter((c) => c.skills.includes(skill.name))
    .map((c) => {
      const use = usedByOf(skill.id, settings).find(
        (u) => u.agentKey === c.agentKey,
      );
      return { context: c, ref: use?.ref ?? null, inLibrary: !!use };
    });

/** How an agent pulls the skill: the label it follows, or one version. */
export const installLinesOf = (skill, ref, agentName = "<agent>") => {
  const pin = typeof ref === "number" ? `--version ${ref}` : `--label ${ref}`;
  return {
    cli: `fi api skill attach ${skill.name} --agent ${slug(agentName)} ${pin}`,
    sdk:
      typeof ref === "number"
        ? `client.skills.get("${skill.name}", version=${ref})`
        : `client.skills.get("${skill.name}", label="${ref}")`,
  };
};
