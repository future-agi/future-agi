/* An environment from a container image: read it, review it, build it. The
   build resets and grades it, then publishes it as a private release. */
import { digest, newId, nowIso } from "../../ids";
import { on, reply } from "../../router";
import { advanceBuilds, startBuild } from "../world/builds";
import { envById, versionOf } from "../world/environments";
import { jobOf } from "./environments";

const worlds = new Map();

const CHECKS = {
  starts_from_pinned_image: "Started from the pinned digest.",
  resets_to_same_state_twice: "Two resets gave the same 3 tables.",
  reference_solution_passes: "The reference solution passed 6 of 6 scenarios.",
  wrong_answer_fails: "A wrong refund amount failed, as it should.",
};
const allChecks = (value) =>
  Object.fromEntries(Object.keys(CHECKS).map((name) => [name, value]));

const column = (name, type = "text") => ({ name, type });
const read = () => ({
  tables: [
    {
      name: "customers",
      row_count: 120,
      columns: [column("id"), column("full_name"), column("email")],
    },
    {
      name: "orders",
      row_count: 340,
      columns: [
        column("id"),
        column("customer_id"),
        column("total", "number"),
        column("status"),
      ],
    },
    {
      name: "refunds",
      row_count: 41,
      columns: [column("id"), column("order_id"), column("amount", "number")],
    },
  ],
  tools: [
    ["find_order", "Finds an order by its number.", false],
    ["check_refund_policy", "Reads the refund rules for an item.", false],
    ["start_refund", "Adds a refund for an order.", true],
  ].map(([name, description, writes]) => ({
    name,
    description,
    mutates_state: writes,
  })),
  personal_data: [
    {
      table: "customers",
      column: "full_name",
      kind: "name",
      action: "replace_with_generated_data",
    },
    {
      table: "customers",
      column: "email",
      kind: "email",
      action: "replace_with_generated_data",
    },
  ],
  relationships: [
    ["orders", "customer_id", "customers"],
    ["refunds", "order_id", "orders"],
  ].map(([from_table, from_column, to_table]) => ({
    from_table,
    from_column,
    to_table,
    to_column: "id",
  })),
});

const STAGES = [
  "resolve_digest",
  "verify_access",
  "detect_runtime",
  "inspect_schema",
];
const stagesUntil = (failed) => {
  const at = STAGES.indexOf(failed);
  return STAGES.map((id, i) => ({
    id,
    status: at < 0 || i < at ? "done" : i === at ? "failed" : "pending",
  }));
};

/** A world as the API answers it, moved on with its build. */
const present = (world) => {
  advanceBuilds();
  const env = world.design_job_id ? envById(world.design_job_id) : null;
  if (world.status === "building" && env?.status === "completed") {
    Object.assign(world, {
      status: "published",
      checks: allChecks("passed"),
      check_details: CHECKS,
      release_digest: `sha256:${versionOf(env, "environment").digest}`,
      suite_digest: `sha256:${versionOf(env, "suite").digest}`,
      scenario_count: env.scenarios.length,
      updated_at: nowIso(),
    });
  }
  return world;
};

/* Private images need a token, so the refusal can be seen: any image whose
   name has "private" in it is refused until one is entered. */
const inspect = ({ body }) => {
  const [repository, pinned] = String(body.image_ref).split("@");
  if (/private/.test(repository) && !body.registry_auth?.token) {
    return reply(409, {
      error: "private_registry_auth_required",
      detail: "This registry is private. Add a read-only token to read it.",
      needs_registry_auth: true,
      failed_stage: "verify_access",
      stages: stagesUntil("verify_access"),
      retryable: true,
    });
  }
  const untagged = pinned ? repository : repository.replace(/:[^:/]+$/, "");
  const resolved = pinned ?? `sha256:${digest(repository)}`;
  const at = nowIso();
  const world = {
    id: newId("image-world"),
    name:
      body.name ||
      untagged
        .split("/")
        .pop()
        .replace(/[^a-z0-9]+/g, "_"),
    image_ref: `${untagged}@${resolved}`,
    runtime: body.runtime === "auto" ? "postgres_rest" : body.runtime,
    probe_source: "image_files",
    resolved_image_digest: resolved,
    status: "inspected",
    design_job_id: null,
    ...read(),
    stages: stagesUntil(null),
    not_read: [],
    artifact_sources: {
      tables: body.schema_sql ? "supplied" : "image",
      tools: body.openapi_spec || body.mcp_tools ? "supplied" : "image",
    },
    reviews: {
      tables: false,
      tools: false,
      personal_data: false,
      relationships: false,
    },
    checks: allChecks("not_run"),
    check_details: {},
    release_digest: null,
    suite_digest: null,
    scenario_count: 0,
    inspected_at: at,
    created_at: at,
    updated_at: at,
  };
  worlds.set(world.id, world);
  return reply(201, world);
};

const withWorld = (handler) => (request) => {
  const world = worlds.get(request.params.id);
  return world
    ? handler(present(world), request)
    : reply(404, { detail: "This image was not found. Inspect it again." });
};

const review = withWorld((world, { body }) => {
  world.reviews[body.section] = Boolean(body.approved);
  world.personal_data.forEach((one) => {
    one.action =
      body.personal_data_actions?.[`${one.table}.${one.column}`] ?? one.action;
  });
  world.updated_at = nowIso();
  return world;
});

const titled = (name) =>
  (name.charAt(0).toUpperCase() + name.slice(1)).replace(/_/g, " ");

const build = withWorld((world, { body }) => {
  if (Object.values(world.reviews).includes(false)) {
    return reply(409, { detail: "Review every section first." });
  }
  world.name = body.name || world.name;
  const env = startBuild({
    name: titled(world.name),
    sourceKind: "container_image",
    image: world.image_ref,
    agent: {
      id: newId("agent"),
      name: titled(world.name),
      provider: "container_image",
    },
  });
  world.status = "building";
  world.design_job_id = env.id;
  return reply(202, jobOf(env));
});

const BASE = "/simulate/api/harness-image-worlds";
export const imageWorldRoutes = [
  on(`get ${BASE}/`, () => [...worlds.values()].map(present)),
  on(`post ${BASE}/inspect/`, inspect),
  on(
    `get ${BASE}/{id}/`,
    withWorld((world) => world),
  ),
  on(`post ${BASE}/{id}/review/`, review),
  on(`post ${BASE}/{id}/build/`, build),
];
