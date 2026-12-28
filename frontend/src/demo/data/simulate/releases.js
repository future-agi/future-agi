/* Ready environments: the private releases published from container images. */
import { on } from "../../router";
import { advanceBuilds } from "../world/builds";
import { ENVIRONMENTS, versionOf } from "../world/environments";

const release = (env) => {
  const environment = versionOf(env, "environment");
  const suite = versionOf(env, "suite");
  return {
    id: environment.id,
    digest: `sha256:${environment.digest}`,
    name: env.name.toLowerCase().replace(/\W+/g, "_"),
    system: false,
    visibility: "organization",
    parent: null,
    provenance: [],
    tools: env.tools.map((tool) => ({
      name: tool.name,
      description: tool.description,
      mutates_state: tool.writes,
    })),
    policy: {
      parameters: [],
      agent_rules: env.rules.map((text, i) => ({ id: `rule-${i + 1}`, text })),
    },
    suites: [
      {
        id: suite.id,
        digest: `sha256:${suite.digest}`,
        name: "Starter scenarios",
        scenario_count: env.scenarios.length,
        origins: { base: env.scenarios.length, specialized: 0, custom: 0 },
        policy_profile: {},
        lock: null,
      },
    ],
    catalogue: {
      title: env.name,
      summary: env.description,
      channel: env.type,
      records: Object.fromEntries(
        env.tables.map(([name, rows]) => [name, rows]),
      ),
      apps: [],
      example_requests: env.scenarios.slice(0, 3).map((one) => one.opening),
    },
    derived_from: null,
    container_image: {
      image_ref: env.image,
      resolved_image_digest: env.image.split("@")[1] ?? null,
      runtime: "postgres_rest",
      inspected_at: env.createdAt,
      artifact_sources: { tables: "image", tools: "image" },
    },
    benchmark_release: null,
  };
};

const releases = () => {
  advanceBuilds();
  return {
    results: ENVIRONMENTS.filter(
      (env) => env.image && env.status === "completed",
    ).map(release),
  };
};

export const releaseRoutes = [
  on("get /simulate/api/harness-releases/", releases),
];
