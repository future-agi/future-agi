/* An environment's sources, and what was read from each file. */
import { DAY, ago, digest, nowIso } from "../../ids";
import { on, reply } from "../../router";
import { ENVIRONMENTS, addVersion, versionOf } from "../world/environments";
import { nameOfScenario, sourcesOf } from "../world/sources";
import { withEnv } from "./shared";

const MB = 1024 * 1024;

const impactOf = ({ upstream }) => [
  ...new Set([
    ...upstream.changes.flatMap((change) => Object.keys(change.outcomes)),
    ...upstream.stale.map((one) => one.key),
  ]),
];

const row = (env, one) => ({
  source_id: one.id,
  filename: one.filename,
  purpose: one.purpose,
  visibility: one.visibility,
  review_id: one.reviewId,
  review_owner_id: env.id,
  updated_at: one.updatedAt,
  unsaved: false,
  rejected_count: 0,
  ...(one.kbFile && { origin: { kind: "knowledge_base", ...one.kbFile } }),
  // Proposed: a newer file waits upstream of the environment's copy.
  ...(one.upstream && {
    changed_upstream: {
      changed_at: one.upstream.at,
      scenario_count: impactOf(one).length,
    },
  }),
  used_by: one.citedBy.map(({ key, citation }) => ({
    scenario_key: key,
    name: nameOfScenario(env, key),
    citations: [citation],
  })),
});

const summary = withEnv((env) => {
  const sources = sourcesOf(env);
  return {
    draft: false,
    snapshot_digest: sources.length ? `sha256:${digest(env.id)}` : null,
    sources: sources.map((one) => row(env, one)),
    validation_status: sources.length ? "accepted" : null,
  };
});

const capabilities = withEnv((env) => {
  const limits = {
    enabled: true,
    max_files: 20,
    max_file_bytes: 25 * MB,
    max_total_bytes: 200 * MB,
  };
  return {
    upload: { ...limits, formats: ["pdf", "txt", "csv", "json"] },
    knowledge_base: { ...limits, formats: ["pdf", "docx", "txt"] },
    environment_version_id:
      versionOf(env, "environment")?.id ?? env.agentVersions[0].id,
    draft: { id: null, revision: 0 },
    participant_visibility_enabled: true,
    participant_visibility_reason: "On for this environment.",
  };
});

const review = ({ params }) => {
  const env = ENVIRONMENTS.find((candidate) =>
    sourcesOf(candidate).some((one) => one.reviewId === params.id),
  );
  if (!env) return reply(404, { detail: "This review was not found." });
  const one = sourcesOf(env).find((s) => s.reviewId === params.id);
  const statements = (one.passages ?? []).map((passage, i) => ({
    statement_id: `${one.id}:${i}`,
    text: passage.text,
    page: passage.page,
  }));
  return {
    id: one.reviewId,
    state: "accepted",
    revision: 1,
    scope: { kind: "environment", id: env.id },
    draft_digest: null,
    preview: {
      sources: [
        {
          pin: { source_id: one.id, role: one.purpose },
          filename: one.filename,
          visibility: one.visibility,
          updated_at: one.updatedAt,
          row_count: one.rows ?? null,
          fields: (one.fields ?? []).map(([name, type]) => ({
            source_field: name,
            inferred_type: type,
          })),
          statements,
          accepted_mappings: (one.fields ?? []).map(([name, type], i) => ({
            source_field: name,
            target_field: `order_items.${name}`,
            data_type: type,
            is_stable_id: i === 0,
            personal_data: false,
          })),
          accepted_rule_ids: statements
            .filter((_, i) => one.passages[i].rule)
            .map((s) => s.statement_id),
        },
      ],
      proposals: {
        policy_rules: statements.map((s) => ({
          rule_id: s.statement_id,
          statement_id: s.statement_id,
          status: "supported",
        })),
        field_mappings: [],
      },
    },
    receipt: null,
    expires_at: ago(-30 * DAY),
  };
};

const withSource = (handler) =>
  withEnv((env, request) => {
    const one = sourcesOf(env).find((s) => s.id === request.params.source_id);
    if (!one) return reply(404, { detail: "This source was not found." });
    return handler(env, one, request);
  });

const placeOf = ({ page, row: line }) =>
  page != null ? { page } : { row: line };
const changeId = (one, i) => `${one.id}:${one.version + 1}:change:${i}`;
const staleId = (one, key) => `${one.id}:${one.version + 1}:stale:${key}`;

/* Proposed: GET …/sources/{source_id}/changes/. */
const changes = withSource((env, one) => {
  const waiting = one.upstream ?? { at: one.updatedAt, changes: [], stale: [] };
  return {
    source_id: one.id,
    from_version: one.version,
    to_version: one.version + (one.upstream ? 1 : 0),
    changed_at: waiting.at,
    expected_environment_version_id: versionOf(env, "environment").id,
    changes: waiting.changes.map((change, i) => ({
      id: changeId(one, i),
      ref: placeOf(change),
      before: change.before,
      after: change.after,
      scenarios: Object.keys(change.outcomes).map((key) => ({
        scenario_key: key,
        name: nameOfScenario(env, key),
      })),
    })),
    stale: waiting.stale.map((item) => ({
      id: staleId(one, item.key),
      scenario_key: item.key,
      name: nameOfScenario(env, item.key),
      ref: placeOf(item),
      before: env.scenarios.find((s) => s.key === item.key).outcome,
      after: item.outcome,
    })),
  };
});

/* Proposed: POST …/changes/accept/ {accepted, expected_environment_version_id}.
   Changed rules and rows make an environment version; the scenarios they
   touch, and the stale ones, make a scenario version. */
const acceptChanges = withSource((env, one, { body }) => {
  if (!one.upstream) {
    return reply(409, { detail: "These changes were already reviewed." });
  }
  if (
    body.expected_environment_version_id !== versionOf(env, "environment").id
  ) {
    return reply(409, {
      detail: "The environment has a newer version. Review the changes again.",
    });
  }
  const taken = (id) => body.accepted.includes(id);
  const kept = one.upstream.changes.filter((_, i) => taken(changeId(one, i)));
  const stale = one.upstream.stale.filter((s) => taken(staleId(one, s.key)));
  const outcomes = Object.assign(
    {},
    ...kept.map((change) => change.outcomes),
    ...stale.map((item) => ({ [item.key]: item.outcome })),
  );
  const edited = Object.keys(outcomes);
  edited.forEach((key) => {
    env.scenarios.find((s) => s.key === key).outcome = outcomes[key];
  });
  kept.forEach((change) => {
    const passage = one.passages?.find((p) => p.text === change.before);
    if (passage) passage.text = change.after;
  });
  if (stale.length) {
    one.passages = one.passages?.filter(
      (p) => !stale.some((item) => item.text === p.text),
    );
    one.citedBy = one.citedBy.filter(
      (cited) => !stale.some((item) => item.key === cited.key),
    );
  }
  const word = one.rows ? "row" : "rule";
  const by = "Demo user";
  const counted = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
  const envVersion = kept.length
    ? addVersion(env, "environment", {
        by,
        summary: `${counted(kept.length, word)} updated from ${one.filename}`,
        diff: {
          ...(!one.rows && {
            contract: {
              rules: {
                removed: kept.map((change) => change.before),
                added: kept.map((change) => change.after),
              },
            },
          }),
          files: { changed: [one.filename] },
        },
      })
    : null;
  const suiteVersion = edited.length
    ? addVersion(env, "suite", {
        by,
        summary: `${counted(edited.length, "scenario")} updated for ${one.filename}`,
        size: env.scenarios.length,
        edited,
      })
    : null;
  one.version += 1;
  one.updatedAt = nowIso();
  one.upstream = null;
  const ref = (version) => version && { id: version.id, label: version.label };
  return {
    environment_version: ref(envVersion),
    suite_version: ref(suiteVersion),
  };
});

const ENV = "/simulate/api/harness-environments/{id}";
export const sourceRoutes = [
  on(`get ${ENV}/sources/`, summary),
  on(`get ${ENV}/sources/{source_id}/changes/`, changes),
  on(`post ${ENV}/sources/{source_id}/changes/accept/`, acceptChanges),
  on(`get ${ENV}/sources/capabilities/`, capabilities),
  on(`get ${ENV}/evidence-imports/`, () => []),
  on("get /simulate/api/harness-source-reviews/{id}/", review),
  on("post /simulate/api/harness-source-reviews/", () =>
    reply(503, {
      detail: "This sample can't read files. Nothing was added.",
    }),
  ),
];
