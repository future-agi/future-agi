/*
  The starts as drawer items, so they open in the setup view like a way to
  connect does. None has its API yet: each is the design, on sample data.
*/
export const SCRATCH_ITEM = {
  id: "scratch",
  name: "Build from scratch",
  icon: "solar:document-add-linear",
  setup: {
    panel: "scratch",
    flush: true,
    subtitle:
      "Describe the world to test in. Connect the agent when it's ready.",
  },
};

export const FROM_CODE_ITEM = {
  id: "from-code",
  name: "From code",
  icon: "solar:code-linear",
  setup: {
    panel: "fromCode",
    flush: true,
    title: "From code",
    subtitle:
      "Build and run environments from the CLI, Python SDK, or your coding agent.",
  },
};

export const CONTAINER_IMAGE_ITEM = {
  id: "container-image",
  name: "World from your image",
  icon: "solar:box-minimalistic-linear",
  setup: {
    panel: "containerImage",
    flush: true,
    title: "World from your image",
    subtitle:
      "Supported runtimes only. We inspect it, you review it, and it becomes a private release once it resets and grades.",
  },
};

export const MCP_ITEM = {
  id: "mcp-world",
  name: "MCP server",
  logo: "mcp",
  setup: { panel: "mcpWorld", uiOnly: true, flush: true },
};

export const SANDBOX_ITEM = {
  id: "saas-sandbox",
  name: "SaaS sandbox",
  icon: "solar:widget-4-linear",
  setup: {
    panel: "sandbox",
    uiOnly: true,
    subtitle:
      "Pick the apps your agent works in and the agent itself. Each app gets a sandbox, seeded to your description.",
  },
};

/** The ready environment and tab a `worldItem` id names; null for any other way. */
export const worldWayOf = (way) => {
  const [, worldId, tab] =
    /^world:(.+):(world|start|customize)$/.exec(way || "") || [];
  return worldId ? { worldId, tab } : null;
};

/** A ready environment, opened on one of its tabs (world, start or customize). */
export const worldItem = (world, initialTab = "world") => ({
  id: `world:${world.id}:${initialTab}`,
  name: world.name,
  tag: world.typeLabel,
  world,
  initialTab,
  setup: {
    panel: "ready",
    subtitle: `${world.scenarioCount} ${world.benchmarkRelease?.isLocked ? (world.scenarioCount === 1 ? "task" : "tasks") : "scenarios"} · ${world.tools} tools · ${world.rules.length} rules`,
  },
});
