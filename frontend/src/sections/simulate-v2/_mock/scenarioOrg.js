/*
  Organising scenarios (roadmap features/scenarios.md): tags, groups and
  grounding serve three different purposes and survive every save.

    tag       describes and filters — risk=duplicate, source=production.
              envState.scenarioTags = [{ id, name, category, color, description }];
              a row carries `tagIds`.
    group     selects existing identities — "Refund release gate", "Smoke".
              envState.scenarioGroups = [{ id, name, description, ids, createdAt,
              version, revs }]; one scenario can be in many groups and is
              still one identity. A group is a suite: a saved set of scenario
              revisions — `revs` is each member's version label when the
              suite was saved, `version` counts the suite's own saves.
              Deleting a group never deletes its scenarios.
    grounding justifies the expected behaviour — a passage, row or span with
              its version and what it supports (setup, policy or expected
              outcome). A row carries `grounding: [{ id, sourceId, ref,
              excerpt, supports, version, note }]`.

  Plus the scenario's lifecycle actions: duplicate to edit (a new identity
  with a parent link), validate on demand, archive, and promotion to a
  regression or benchmark (which freezes its checks).
*/
import { envChangePatch } from "./versions";
import { proveOnAdd } from "./addScenarios";
import { validateScenario } from "./scenarioValidation";
import { scenarioVersionOf } from "./scenarioVersion";

export const TAG_CATEGORIES = [
  { id: "risk", label: "Risk" },
  { id: "domain", label: "Domain" },
  { id: "source", label: "Source" },
  { id: "failure", label: "Failure type" },
  { id: "other", label: "Other" },
];
export const TAG_COLORS = [
  "#64748B",
  "#2563EB",
  "#7857FC",
  "#EA580C",
  "#CA8A04",
  "#16A34A",
  "#DC2626",
];
export const SUGGESTED_TAGS = [
  "risk=duplicate",
  "risk=refund",
  "source=production",
  "failure=tool-error",
  "domain=billing",
];

export const SUPPORTS = [
  { id: "setup", label: "Setup" },
  { id: "policy", label: "Policy" },
  { id: "expected", label: "Expected outcome" },
];

const slug = (s) =>
  String(s || "")
    .toLowerCase()
    .replace(/[^a-z0-9=]+/g, "-")
    .replace(/^-+|-+$/g, "");
const now = () => new Date().toISOString();

/* 2431 → "2,431": counts are exact, never "many". */
export const fmt = (n) => Number(n || 0).toLocaleString("en-US");

export const tagsOf = (envState) => envState?.scenarioTags || [];
export const groupsOf = (envState) => envState?.scenarioGroups || [];
export const tagIdsOf = (row) => row?.tagIds || [];
export const groupsOfRow = (envState, id) =>
  groupsOf(envState).filter((g) => g.ids.includes(id));

/** A tag by name — made when it doesn't exist yet. Category from "key=value". */
export const ensureTag = (envState, name) => {
  const existing = tagsOf(envState).find(
    (t) => t.name.toLowerCase() === String(name).trim().toLowerCase(),
  );
  if (existing) return { tag: existing, tags: tagsOf(envState) };
  const key = String(name).split("=")[0];
  const category = TAG_CATEGORIES.some((c) => c.id === key) ? key : "other";
  const tag = {
    id: `tag-${slug(name)}`,
    name: String(name).trim(),
    category,
    color: TAG_COLORS[tagsOf(envState).length % TAG_COLORS.length],
    description: "",
  };
  return { tag, tags: [...tagsOf(envState), tag] };
};

/* Tags and groups are organisation — they change no graded content, so they
   make no environment version and past results stay as they were. */

/** Add (or remove) one tag on these scenarios. */
export const tagPatch = (envState, ids, name, on = true) => {
  const { tag, tags } = ensureTag(envState, name);
  return {
    scenarioTags: tags,
    scenarios: (envState.scenarios || []).map((r) =>
      ids.includes(r.id)
        ? {
            ...r,
            tagIds: on
              ? [...new Set([...tagIdsOf(r), tag.id])]
              : tagIdsOf(r).filter((t) => t !== tag.id),
          }
        : r,
    ),
  };
};

/** Rename, recolour or describe a tag — its identity holds across every view. */
export const editTagPatch = (envState, id, fields) => ({
  scenarioTags: tagsOf(envState).map((t) =>
    t.id === id ? { ...t, ...fields } : t,
  ),
});

/** Delete a tag — it comes off every scenario; scenarios themselves stay. */
export const deleteTagPatch = (envState, id) => ({
  scenarioTags: tagsOf(envState).filter((t) => t.id !== id),
  scenarios: (envState.scenarios || []).map((r) =>
    tagIdsOf(r).includes(id)
      ? { ...r, tagIds: tagIdsOf(r).filter((t) => t !== id) }
      : r,
  ),
});

/** The suite's earlier versions plus the one now being replaced. */
const historyWith = (group) => [
  ...(group.history || []),
  {
    version: group.version || 1,
    ids: group.ids,
    revs: group.revs || {},
    savedAt: now(),
  },
];

/** Add scenarios to a group (made when new) — the same identities, not copies.
 *  A suite pins each member at the revision it had when it joined; changing
 *  who is in it saves the suite again (version + 1). */
export const groupPatch = (envState, ids, name, on = true) => {
  const groups = groupsOf(envState);
  const existing = groups.find(
    (g) => g.name.toLowerCase() === String(name).trim().toLowerCase(),
  );
  const group = existing || {
    id: `grp-${slug(name)}-${Date.now().toString(36)}`,
    name: String(name).trim(),
    description: "",
    ids: [],
    createdAt: now(),
  };
  const memberIds = on
    ? [...new Set([...group.ids, ...ids])]
    : group.ids.filter((x) => !ids.includes(x));
  const rowById = new Map((envState.scenarios || []).map((r) => [r.id, r]));
  const bumped = !!existing && memberIds.length !== group.ids.length;
  const next = {
    ...group,
    /* The version this save replaces, kept so two versions can be compared. */
    ...(bumped && { history: historyWith(group) }),
    ids: memberIds,
    /* Kept members stay on the revision they were saved at; new ones pin now. */
    revs: Object.fromEntries(
      memberIds.map((id) => [
        id,
        group.revs?.[id] || scenarioVersionOf(rowById.get(id)),
      ]),
    ),
    version: (group.version || 1) + (bumped ? 1 : 0),
  };
  return {
    scenarioGroups: existing
      ? groups.map((g) => (g.id === group.id ? next : g))
      : [...groups, next],
  };
};

/** The suite's own version — 1 for one saved before suites were versioned. */
export const suiteVersionOf = (group) => group?.version || 1;

/** Members edited since the suite was saved: [{ id, title, pinned, now }].
 *  A member with no recorded revision (an older suite) isn't counted. */
export const newerThanSuiteOf = (group, rows) => {
  const byId = new Map((rows || []).map((r) => [r.id, r]));
  return (group?.ids || [])
    .map((id) => {
      const r = byId.get(id);
      const pinned = group.revs?.[id];
      return r && pinned && scenarioVersionOf(r) !== pinned
        ? {
            id,
            title: r.title || r.summary || r.name || id,
            pinned,
            now: scenarioVersionOf(r),
          }
        : null;
    })
    .filter(Boolean);
};

/** Update suite: re-pin every member at its current revision and save the
 *  suite as its next version. Membership doesn't change. */
export const updateSuitePatch = (envState, id) => {
  const rowById = new Map((envState.scenarios || []).map((r) => [r.id, r]));
  return {
    scenarioGroups: groupsOf(envState).map((g) =>
      g.id === id
        ? {
            ...g,
            history: historyWith(g),
            revs: Object.fromEntries(
              g.ids.map((x) => [x, scenarioVersionOf(rowById.get(x))]),
            ),
            version: suiteVersionOf(g) + 1,
          }
        : g,
    ),
  };
};

/** Take one tag off these scenarios. The tag itself stays, even at 0. */
export const untagPatch = (envState, ids, name) => {
  const tag = tagsOf(envState).find(
    (t) => t.name.toLowerCase() === String(name).trim().toLowerCase(),
  );
  if (!tag) return {};
  return {
    scenarios: (envState.scenarios || []).map((r) =>
      ids.includes(r.id)
        ? { ...r, tagIds: tagIdsOf(r).filter((t) => t !== tag.id) }
        : r,
    ),
  };
};

/** How many scenarios carry a tag / sit in a suite — what a delete removes it from. */
export const tagCountOf = (envState, id) =>
  (envState?.scenarios || []).filter((r) => tagIdsOf(r).includes(id)).length;

/** Rename a suite — same identity, same members, same version. */
export const renameGroupPatch = (envState, id, name) => {
  const next = String(name || "").trim();
  const clash = groupsOf(envState).some(
    (g) => g.id !== id && g.name.toLowerCase() === next.toLowerCase(),
  );
  if (!next || clash) return {};
  return {
    scenarioGroups: groupsOf(envState).map((g) =>
      g.id === id ? { ...g, name: next } : g,
    ),
  };
};

/** "release/refunds" → { folder: "release", leaf: "refunds" }. Suites stay
 *  flat; a slash in the name only groups them in lists. */
export const folderOf = (name) => {
  const i = String(name || "").lastIndexOf("/");
  return i < 0
    ? { folder: "", leaf: String(name || "") }
    : { folder: name.slice(0, i).trim(), leaf: name.slice(i + 1).trim() };
};

/** The earlier versions a suite can be compared with, newest first. */
export const suiteVersionsOf = (group) =>
  (group?.history || []).map((h) => h.version).sort((a, b) => b - a);

/** A suite now against one of its earlier versions: who joined, who left and
 *  who was re-pinned at a newer revision. null when that version isn't kept. */
export const suiteDiffOf = (group, rows, fromVersion) => {
  const prev = (group?.history || []).find((h) => h.version === fromVersion);
  if (!prev) return null;
  const byId = new Map((rows || []).map((r) => [r.id, r]));
  const order = new Map((rows || []).map((r, i) => [r.id, i + 1]));
  const who = (id) => byId.get(id)?.persona?.name || "";
  const title = (id) => {
    const r = byId.get(id);
    return r?.title || r?.summary || r?.name || id;
  };
  /* Row number + actor tell two scenarios with one title apart. */
  const item = (id, extra) => ({
    id,
    title: title(id),
    no: order.get(id) || null,
    who: who(id),
    ...extra,
  });
  const cur = group.revs || {};
  return {
    from: fromVersion,
    to: suiteVersionOf(group),
    added: group.ids
      .filter((id) => !prev.ids.includes(id))
      .map((id) => item(id)),
    removed: prev.ids
      .filter((id) => !group.ids.includes(id))
      .map((id) => item(id)),
    newer: group.ids
      .filter(
        (id) =>
          prev.ids.includes(id) && prev.revs[id] && prev.revs[id] !== cur[id],
      )
      .map((id) => item(id, { was: prev.revs[id], now: cur[id] })),
  };
};

/**
 * What a bulk tag or suite change would do to this exact selection, for the
 * confirm: who it touches, who is left out (already has it / isn't in it),
 * and the suite's version afterwards.
 */
export const bulkOrgPreviewOf = (kind, rows, value, envState) => {
  const name = String(value || "").trim();
  const lower = name.toLowerCase();
  const tag = tagsOf(envState).find((t) => t.name.toLowerCase() === lower);
  const group = groupsOf(envState).find((g) => g.name.toLowerCase() === lower);
  const has = (r) =>
    kind === "tag" || kind === "untag"
      ? !!tag && tagIdsOf(r).includes(tag.id)
      : !!group && group.ids.includes(r.id);
  const adding = kind === "tag" || kind === "group";
  const affected = rows.filter((r) => (adding ? !has(r) : has(r))).length;
  const isSuite = kind === "group" || kind === "ungroup";
  return {
    affected,
    skipped: rows.length - affected,
    isNew: isSuite && !group,
    nextVersion: isSuite
      ? group
        ? suiteVersionOf(group) + (affected ? 1 : 0)
        : 1
      : null,
  };
};

/** What an Undo needs: the tag list, the suites, and each touched row's tags. */
export const orgSnapshotOf = (envState, ids) => ({
  tags: tagsOf(envState),
  groups: groupsOf(envState),
  tagIds: Object.fromEntries(
    (envState.scenarios || [])
      .filter((r) => ids.includes(r.id))
      .map((r) => [r.id, tagIdsOf(r)]),
  ),
});

export const restoreOrgPatch = (envState, snap) => ({
  scenarioTags: snap.tags,
  scenarioGroups: snap.groups,
  scenarios: (envState.scenarios || []).map((r) =>
    snap.tagIds[r.id] ? { ...r, tagIds: snap.tagIds[r.id] } : r,
  ),
});

/** Delete a group — its scenarios stay in the environment and in other groups. */
export const deleteGroupPatch = (envState, id) => ({
  scenarioGroups: groupsOf(envState).filter((g) => g.id !== id),
});

/** One citation on one scenario. */
export const groundPatch = (envState, rowId, cite) => ({
  scenarios: (envState.scenarios || []).map((r) =>
    r.id === rowId
      ? {
          ...r,
          grounding: [
            ...(r.grounding || []),
            { id: `g-${Date.now().toString(36)}`, at: now(), ...cite },
          ],
        }
      : r,
  ),
});
export const ungroundPatch = (envState, rowId, citeId) => ({
  scenarios: (envState.scenarios || []).map((r) =>
    r.id === rowId
      ? { ...r, grounding: (r.grounding || []).filter((g) => g.id !== citeId) }
      : r,
  ),
});

/**
 * A citation whose source moved on since it was cited (Week 2): the source's
 * version now, and what the person can do — keep pinned, re-ground, archive.
 */
export const staleGroundingOf = (row, envState) =>
  (row.grounding || [])
    .map((g) => {
      const src = (envState?.sources || []).find((s) => s.id === g.sourceId);
      return src && g.version && src.version > g.version
        ? { ...g, now: src.version, sourceName: src.name }
        : null;
    })
    .filter(Boolean);

export const keepPinnedGroundPatch = (envState, rowId, citeId) => ({
  scenarios: (envState.scenarios || []).map((r) =>
    r.id === rowId
      ? {
          ...r,
          grounding: (r.grounding || []).map((g) =>
            g.id === citeId ? { ...g, pinned: true } : g,
          ),
        }
      : r,
  ),
});
export const regroundPatch = (envState, rowId, citeId) => {
  const row = (envState.scenarios || []).find((r) => r.id === rowId);
  const cite = row?.grounding?.find((g) => g.id === citeId);
  const src = (envState.sources || []).find((s) => s.id === cite?.sourceId);
  return {
    scenarios: (envState.scenarios || []).map((r) =>
      r.id === rowId
        ? {
            ...r,
            recheck: true,
            grounding: (r.grounding || []).map((g) =>
              g.id === citeId
                ? {
                    ...g,
                    version: src?.version,
                    pinned: false,
                    regroundedAt: now(),
                  }
                : g,
            ),
          }
        : r,
    ),
    ...envChangePatch(
      envState,
      "rules",
      `${row?.title || "A scenario"} moved to ${src?.name} v${src?.version}`,
    ),
  };
};

/** Duplicate to edit: a new identity, a draft, linked to its parent. */
export const duplicatePatch = (envState, rows) => {
  const at = now();
  const copies = rows.map((r) => ({
    ...r,
    id: `${r.id}-copy-${Date.now().toString(36)}`,
    title: `${r.title || r.summary || "Scenario"} (copy)`,
    parentId: r.id,
    proposed: { at, source: "manual" },
    runs: undefined,
    critical: false,
    promoted: null,
  }));
  return { scenarios: [...(envState.scenarios || []), ...copies], copies };
};

/**
 * Validate on demand — against the environment (records, tools, rules, a
 * wrong answer fails, a correct one can pass) when its state is given, else
 * the admission gates alone. → [{ id, title, result: { pass, gates, failed? } }]
 */
export const validateRows = (rows, env, envLabel, envState) =>
  rows.map((r) => {
    if (!envState)
      return {
        id: r.id,
        title: r.title || r.summary || r.id,
        result: proveOnAdd(r, env, envLabel),
      };
    const v = validateScenario(r, env, envState);
    const bad = v.checks.find((c) => !c.pass);
    return {
      id: r.id,
      title: r.title || r.summary || r.id,
      result: {
        pass: v.pass,
        gates: v.checks.map((c) => ({
          id: c.id,
          label: c.label,
          pass: c.pass,
        })),
        ...(bad && {
          failed: { id: bad.id, label: bad.label, reason: bad.reason },
        }),
      },
    };
  });

export const validatePatch = (envState, results) => {
  const byId = new Map(results.map((x) => [x.id, x.result]));
  return {
    scenarios: (envState.scenarios || []).map((r) =>
      byId.has(r.id)
        ? {
            ...r,
            validatedAt: now(),
            ...(byId.get(r.id).pass
              ? { blocked: null }
              : {
                  blocked: {
                    gate: byId.get(r.id).failed.id,
                    reason: byId.get(r.id).failed.reason,
                  },
                }),
          }
        : r,
    ),
  };
};

/** Archive: out of new default selections, kept in history and past runs. */
export const archivePatch = (envState, ids) => ({
  scenarios: (envState.scenarios || []).map((r) =>
    ids.includes(r.id) ? { ...r, archived: true, archivedAt: now() } : r,
  ),
  ...envChangePatch(
    envState,
    "scenarios",
    `Archived ${ids.length} scenario${ids.length === 1 ? "" : "s"}`,
  ),
});

/**
 * Promote: a regression freezes the reviewed case and its checks (and makes
 * it must-pass); a benchmark also fixes its suite and grading policy.
 */
export const promotePatch = (envState, ids, kind = "regression") => ({
  scenarios: (envState.scenarios || []).map((r) =>
    ids.includes(r.id)
      ? { ...r, critical: true, promoted: { kind, at: now() } }
      : r,
  ),
  ...envChangePatch(envState, "scenarios", `Promoted ${ids.length} to ${kind}`),
});

/** An export of these scenarios — definitions only, never evaluator-only references. */
export const exportScenarios = (rows) =>
  JSON.stringify(
    rows.map((r) => ({
      id: r.id,
      title: r.title,
      situation: r.task || r.situation,
      expected: r.expected,
      tags: r.tagIds || [],
      grounding: (r.grounding || []).map((g) => ({
        ref: g.ref,
        supports: g.supports,
      })),
    })),
    null,
    2,
  );

/* The commands a developer would type — roadmap CLI names. */
export const scenarioCli = {
  create: (env) =>
    `fi sim scenarios create --environment ${env?.id || "<env>"} --file ./scenario.yaml`,
  /* A proposal's fields, edited before it's added. */
  update: (id, env) =>
    `fi sim scenarios update ${id || "<scenario>"} --environment ${env?.id || "<env>"} --file ./scenario.yaml`,
  tag: (ids, tag) =>
    `fi sim scenarios tag ${ids.slice(0, 2).join(" ")}${ids.length > 2 ? " …" : ""} --add ${tag || "risk=duplicate"}`,
  untag: (ids, tag) =>
    `fi sim scenarios tag ${ids.slice(0, 2).join(" ")}${ids.length > 2 ? " …" : ""} --remove ${tag || "risk=duplicate"}`,
  ungroup: (ids, group) =>
    `fi sim scenarios suite remove "${group || "Refund release gate"}" ${ids.slice(0, 2).join(" ")}${ids.length > 2 ? " …" : ""}`,
  group: (ids, group) =>
    `fi sim scenarios suite add "${group || "Refund release gate"}" ${ids.slice(0, 2).join(" ")}${ids.length > 2 ? " …" : ""}`,
  ground: (id) =>
    `fi sim scenarios cite ${id} --source <source-ref> --supports expected`,
  validate: (ids) =>
    `fi sim scenarios validate ${ids.slice(0, 2).join(" ")}${ids.length > 2 ? " …" : ""}`,
  duplicate: (id) => `fi sim scenarios duplicate ${id}`,
  promote: (ids, kind = "regression") =>
    `fi sim scenarios promote ${ids.slice(0, 2).join(" ")}${ids.length > 2 ? " …" : ""} --to ${kind}`,
  export: (env) =>
    `fi sim scenarios export --environment ${env?.id || "<env>"} --destination ./scenarios.json`,
};

/**
 * Running a group (roadmap scenarios.md: "Selecting a group for a run
 * resolves its current eligible scenarios. Invalid, archived or stale cases
 * are shown separately … they do not disappear from the count").
 *   { run: [ids], left: [{ id, title, why }] }
 * `stateOf` (the Scenarios tab's) adds what the row alone can't say —
 * outdated or stale.
 */
export const groupRunPlanOf = (group, rows, stateOf) => {
  const byId = new Map((rows || []).map((r) => [r.id, r]));
  const run = [];
  const left = [];
  (group?.ids || []).forEach((id) => {
    const r = byId.get(id);
    if (!r)
      return left.push({
        id,
        title: "A deleted scenario",
        why: "No longer in this environment",
      });
    const title = r.title || r.summary || r.name || id;
    if (r.archived) return left.push({ id, title, why: "Archived" });
    if (r.blocked)
      return left.push({ id, title, why: `Blocked — ${r.blocked.reason}` });
    if (r.proposed)
      return left.push({
        id,
        title,
        why: "Still a proposal — add it to the set first",
      });
    const st = stateOf ? stateOf(r) : null;
    if (st && st.canRun === false)
      return left.push({
        id,
        title,
        why: `${st.label}${st.why ? ` — ${st.why}` : ""}`,
      });
    return run.push(id);
  });
  return { run, left };
};
