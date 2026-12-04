/*
  Sample tags and suites on the returns line, so the Scenarios tab looks lived
  in. Idempotent: applied on every load, and a no-op once the environment has
  any tag or suite of its own (even an empty list), so nothing a person made
  or deleted comes back. Tags describe and filter; suites are exact sets, and
  release/refunds is at v2 with v1 kept so Compare versions has something to
  show. Three of its members are pinned at an older revision, which is what
  "N newer than the suite" counts. No scenario row's version is changed.
*/
const ENV_ID = "env-returns-line";
const AT = "2026-11-20T10:00:00.000Z";
const THEN = "2026-11-24T14:30:00.000Z";

const TAGS = [
  ["risk=refund", "risk", "#2563EB", 0, 12],
  ["risk=fraud", "risk", "#DC2626", 8, 14],
  ["source=production", "source", "#7857FC", 4, 20],
  ["domain=returns", "domain", "#16A34A", 12, 28],
  ["domain=billing", "domain", "#CA8A04", 24, 30],
  ["failure=tool_error", "failure", "#EA580C", 2, 8],
];

const slug = (s) => s.replace(/[^a-z0-9]+/gi, "-");

const seedIn = (es) => {
  if (!es || es.scenarioTags !== undefined || es.scenarioGroups !== undefined)
    return es;
  const live = (es.scenarios || []).filter(
    (r) => !r.archived && !r.retired && !r.proposed,
  );
  if (live.length < 30) return es;
  const ids = live.slice(0, 40).map((r) => r.id);
  const tags = TAGS.map(([name, category, color]) => ({
    id: `tag-${slug(name)}`,
    name,
    category,
    color,
    description: "",
  }));
  const tagsOfId = {};
  const put = (id, tagId) => {
    tagsOfId[id] = [...new Set([...(tagsOfId[id] || []), tagId])];
  };
  TAGS.forEach(([name, , , from, to]) => {
    ids.slice(from, to).forEach((id) => put(id, `tag-${slug(name)}`));
  });
  /* failure=tool_error also on a few later ones. */
  ids.slice(20, 23).forEach((id) => put(id, "tag-failure-tool_error"));
  const pin = (list, older = []) =>
    Object.fromEntries(
      list.map((id) => [id, older.includes(id) ? "0.9.0" : "1.0.0"]),
    );
  const refunds = ids.slice(0, 10);
  const v1 = ids.slice(2, 12);
  const group = (key, name, list, extra) => ({
    id: `grp-${key}`,
    name,
    description: "",
    ids: list,
    createdAt: AT,
    version: 1,
    revs: pin(list),
    ...extra,
  });
  const groups = [
    group("release-refunds", "release/refunds", refunds, {
      version: 2,
      revs: pin(refunds, [ids[1], ids[4], ids[6]]),
      history: [
        /* v1 pinned older revisions, so every change to v2 moves forward. */
        {
          version: 1,
          ids: v1,
          revs: { ...pin(v1, [ids[3]]), [ids[4]]: "0.8.0", [ids[6]]: "0.8.0" },
          savedAt: THEN,
        },
      ],
    }),
    group("release-returns-core", "release/returns-core", ids.slice(12, 22)),
    group("regression-nightly", "regression/nightly", ids.slice(0, 25)),
  ];
  return {
    ...es,
    scenarioTags: tags,
    scenarioGroups: groups,
    scenarios: es.scenarios.map((r) =>
      tagsOfId[r.id]
        ? {
            ...r,
            tagIds: [...new Set([...(r.tagIds || []), ...tagsOfId[r.id]])],
          }
        : r,
    ),
  };
};

export const withScenarioOrgSeed = (state) => {
  const es = state?.byEnv?.[ENV_ID];
  const out = seedIn(es);
  return out === es
    ? state
    : { ...state, byEnv: { ...state.byEnv, [ENV_ID]: out } };
};
