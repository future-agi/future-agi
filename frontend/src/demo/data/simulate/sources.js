/* An environment's sources, and what was read from each file. */
import { DAY, ago, digest } from "../../ids";
import { on, reply } from "../../router";
import { ENVIRONMENTS, versionOf } from "../world/environments";
import { nameOfScenario, sourcesOf } from "../world/sources";
import { withEnv } from "./shared";

const MB = 1024 * 1024;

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

const ENV = "/simulate/api/harness-environments/{id}";
export const sourceRoutes = [
  on(`get ${ENV}/sources/`, summary),
  on(`get ${ENV}/sources/capabilities/`, capabilities),
  on(`get ${ENV}/evidence-imports/`, () => []),
  on("get /simulate/api/harness-source-reviews/{id}/", review),
  on("post /simulate/api/harness-source-reviews/", () =>
    reply(503, {
      detail: "This sample can't read files. Nothing was added.",
    }),
  ),
];
