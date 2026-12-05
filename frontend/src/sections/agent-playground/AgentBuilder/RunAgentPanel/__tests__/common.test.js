import { describe, it, expect } from "vitest";
import { buildNodeOutputTree, getNodeConfig } from "../common";

describe("getNodeConfig", () => {
  it("returns prompt config for 'llm_prompt' type", () => {
    const config = getNodeConfig("llm_prompt");
    expect(config.iconSrc).toContain("ic_chat_single");
    expect(config.color).toBe("status.warning.fg");
  });

  it("returns agent config for 'agent' type", () => {
    const config = getNodeConfig("agent");
    expect(config.iconSrc).toContain("ic_agents");
    expect(config.color).toBe("text.secondary");
  });

  it("returns eval config for 'eval' type", () => {
    const config = getNodeConfig("eval");
    expect(config.iconSrc).toContain("ic_rounded_square");
    expect(config.color).toBe("status.success.fg");
  });

  it("returns default config for unknown type", () => {
    const config = getNodeConfig("unknown_type");
    expect(config.color).toBe("text.secondary");
  });

  it("returns default config for undefined type", () => {
    const config = getNodeConfig(undefined);
    expect(config.color).toBe("text.secondary");
  });
});

describe("buildNodeOutputTree", () => {
  const brief = {
    id: "run",
    status: "completed",
    started_at: "2026-01-01T00:00:00Z",
    completed_at: "2026-01-01T00:00:01.250Z",
    error_message: null,
  };

  it("maps nested execution-detail records and skips unexecuted nodes", () => {
    const rows = buildNodeOutputTree([
      { id: "skipped", type: "atomic", node_execution: null },
      {
        id: "group",
        type: "subgraph",
        name: "Nested agent",
        sub_graph: {
          id: "graph",
          node_connections: [],
          nodes: [{ id: "inner", name: "Generate", type: "atomic", node_execution: brief }],
        },
      },
    ]);
    expect(rows).toEqual([{
      id: "group",
      name: "Nested agent",
      type: "agent",
      children: [{
        id: "group__inner",
        name: "Generate",
        type: "llm_prompt",
        duration: 1250,
        children: [],
      }],
    }]);
  });

  it("omits duration for unfinished runs and preserves zero duration", () => {
    const [running, instant] = buildNodeOutputTree([
      { id: "running", node_execution: { ...brief, status: "running", completed_at: null } },
      { id: "instant", node_execution: { ...brief, completed_at: brief.started_at } },
    ]);
    expect(running).not.toHaveProperty("duration");
    expect(instant.duration).toBe(0);
  });
});
