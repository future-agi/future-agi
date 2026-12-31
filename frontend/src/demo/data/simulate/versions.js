/* Version lists, defaults, differences and the History page. */
import { on, reply } from "../../router";
import { newestFirst } from "../world/environments";
import { membersOf, suiteChanges } from "../world/members";
import { actorRef } from "../world/people";
import { defaultsOf, runResults, withEnv } from "./shared";
import { lockActions, lockedVersionsOf } from "./training";

const PIECES = ["agent", "environment", "suite"];

const versionRow = (env, piece, version) => ({
  id: version.id,
  label: version.label,
  name: version.name ?? null,
  status: "active",
  is_default: defaultsOf(env)[piece] === version.n,
  created_at: version.at,
  created_by: actorRef(version.by),
  origin:
    version.origin ??
    (version.fromEpoch
      ? "epoch"
      : version.by === "Builder"
        ? "build"
        : "manual"),
  built_at: version.at,
  summary: version.summary,
  hash: version.digest,
  parent_id:
    env[`${piece}Versions`].find((one) => one.n === version.n - 1)?.id ?? null,
  derived_from_agent_version_id: null,
  scenario_count: piece === "suite" ? membersOf(env, version.n).length : null,
  source:
    piece === "agent"
      ? {
          kind: env.sourceKind,
          repository: env.repository ?? null,
          ref: version.ref ?? null,
          commit_sha: version.commit ?? null,
        }
      : null,
  prompt: piece === "agent" ? env.prompt ?? null : null,
  preflight_status: piece === "agent" ? "passed" : null,
  preflight_report: null,
  preflighted_at: piece === "agent" ? version.at : null,
  check_started_at: null,
  credential_names: [],
  required_variable_names: [],
  activation_outcome: null,
  requested_here: piece === "agent" ? true : null,
  pickable: true,
  discardable: false,
  candidate_state: null,
  saved_without_check: false,
});

const listOf = (env) => ({
  ...Object.fromEntries(
    PIECES.map((piece) => [
      piece,
      [...env[`${piece}Versions`]]
        .reverse()
        .map((one) => versionRow(env, piece, one)),
    ]),
  ),
  locked_versions: lockedVersionsOf(env),
  benchmark_release: null,
  upstream_update: null,
});
const list = withEnv(listOf);

const setDefault = withEnv((env, { params }) => {
  const version = env[`${params.piece}Versions`]?.find(
    (one) => one.id === params.version_id,
  );
  if (!version) return reply(404, { detail: "This version was not found." });
  env.defaults = { ...env.defaults, [params.piece]: version.n };
  return versionRow(env, params.piece, version);
});

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

const joined = (parts) => ({
  added: parts.flatMap((part) => part?.added ?? []),
  removed: parts.flatMap((part) => part?.removed ?? []),
  changed: [...new Set(parts.flatMap((part) => part?.changed ?? []))],
});
// Several versions apart: every step's changes, one after another.
const mergeDiffs = (diffs) => ({
  contract: {
    tools: joined(diffs.map((one) => one.contract?.tools)),
    rules: joined(diffs.map((one) => one.contract?.rules)),
  },
  sub_goals: {},
  actors: {},
  files: joined(diffs.map((one) => one.files)),
});

const swapped = (part) => ({
  ...part,
  added: part.removed,
  removed: part.added,
});
const reversed = ({ contract, files }) => ({
  contract: { tools: swapped(contract.tools), rules: swapped(contract.rules) },
  files: swapped(files),
});

const diff = withEnv((env, { params, query }) => {
  const versions = env[`${params.piece}Versions`] ?? [];
  const version = versions.find((one) => one.id === params.version_id);
  if (!version) return reply(404, { detail: "This version was not found." });
  const against =
    versions.find((one) => one.id === query.against) ??
    versions.find((one) => one.n === version.n - 1);
  if (!against) return { summary: version.summary, diff: null };
  // Against a newer version, what was added since reads as removed.
  const back = against.n > version.n;
  const [older, newer] = back ? [version, against] : [against, version];
  if (params.piece === "suite") {
    const { added, edited } = suiteChanges(env, older.n, newer.n);
    const keys = added.map((one) => one.key);
    return {
      summary: `${plural(added.length, "scenario")} ${back ? "removed" : "added"}, ${edited.length} edited`,
      diff: {
        added: back ? [] : keys,
        removed: back ? keys : [],
        changed: Object.fromEntries(
          edited.map((one) => [one.key, ["ideal_outcome"]]),
        ),
      },
    };
  }
  if (params.piece === "agent") {
    return {
      summary: version.summary,
      diff: { source: version.commit !== against.commit, variables: {} },
    };
  }
  const merged = mergeDiffs(
    versions
      .filter((one) => one.n > older.n && one.n <= newer.n)
      .map((one) => one.diff ?? {}),
  );
  return {
    summary: newer.summary,
    diff: back ? { ...merged, ...reversed(merged) } : merged,
  };
});

const members = withEnv((env, { params, query }) => {
  const version = env.suiteVersions.find((one) => one.id === params.version_id);
  const all = membersOf(env, version?.n).map((one) => ({
    scenario_key: one.key,
    number: one.number,
    name: one.name,
    use_case: one.useCase,
    issue_cluster_id: null,
    issue_project_id: null,
  }));
  if (!query.paged) return all;
  const from = Number(query.cursor) || 0;
  const size = Number(query.limit) || 50;
  return {
    items: all.slice(from, from + size),
    next: from + size < all.length ? String(from + size) : null,
    total: all.length,
  };
});

const historyOf = (env) => {
  const versionEntry = (piece, noun) => (one) => ({
    id: one.id,
    kind: `${piece}_version`,
    occurred_at: one.at,
    title: `${noun} ${one.label}`,
    summary: one.summary,
    actor: actorRef(one.by),
    origin: one.origin ?? (one.by === "Builder" ? "build" : "manual"),
    version_label: one.label,
    status: "active",
    scenario_count: piece === "suite" ? membersOf(env, one.n).length : null,
    run_id: null,
    test_execution_id: null,
    run_number: null,
    pass_rate: null,
    outcome_status: null,
  });
  const runEntry = (run) => {
    const { rows, counts, passRate } = runResults(env, run);
    return {
      id: run.id,
      kind: "run",
      occurred_at: run.startedAt,
      title: `Run ${run.n}`,
      summary: `${counts.passed} of ${rows.length} scenarios passed`,
      actor: actorRef(run.by),
      origin: null,
      version_label: `v${run.suite}`,
      status: run.state,
      scenario_count: rows.length,
      run_id: run.id,
      test_execution_id: run.id,
      run_number: run.n,
      pass_rate: passRate == null ? null : Math.round(passRate),
      outcome_status:
        run.state === "running"
          ? "running"
          : counts.failed
            ? "failed"
            : "passed",
    };
  };
  return [
    ...newestFirst(env.runs).map(runEntry),
    ...env.suiteVersions.map(versionEntry("suite", "Suite")),
    ...env.environmentVersions.map(versionEntry("environment", "Environment")),
  ].sort((a, b) => b.occurred_at.localeCompare(a.occurred_at));
};

const history = withEnv((env, { query }) => {
  const kinds = [query.kind ?? []]
    .flat()
    .flatMap((one) => String(one).split(","));
  const limit = Number(query.limit) || 25;
  const all = historyOf(env).filter(
    (one) =>
      (!kinds.length || kinds.includes(one.kind)) &&
      (!query.before || one.occurred_at < query.before),
  );
  const results = all.slice(0, limit);
  const more = all.length > limit;
  return {
    results,
    next_before: more ? results.at(-1).occurred_at : null,
    next_before_id: more ? results.at(-1).id : null,
    has_more: more,
  };
});

const BASE = "/simulate/api/harness-environments/{id}";
export const versionRoutes = [
  on(`get ${BASE}/versions/`, list),
  ...["lock", "unlock"].map((action) =>
    on(
      `post ${BASE}/versions/${action}/`,
      withEnv((env) => {
        lockActions[action](env);
        return listOf(env);
      }),
    ),
  ),
  on(`get ${BASE}/scenarios/history/`, history),
  on(`get ${BASE}/versions/suite/{version_id}/members/`, members),
  on(`get ${BASE}/versions/suite/{version_id}/members/page/`, (request) =>
    members({ ...request, query: { ...request.query, paged: true } }),
  ),
  on(`get ${BASE}/versions/{piece}/{version_id}/diff/`, diff),
  on(`post ${BASE}/versions/{piece}/{version_id}/default/`, setDefault),
  on(`get ${BASE}/drafts/`, () => ({
    environment: null,
    suite: null,
    set_aside: [],
    validation: null,
    candidates: null,
    validation_required: false,
  })),
];
