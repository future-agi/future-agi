import { describe, expect, it } from "vitest";

import {
  formatProjectEvals,
  getReplaySessionsFormDefaultValues,
  getRunSimulationPayload,
  replaySessionsFormSchema,
} from "../common";

const createdReplay = (suggestions) => ({
  id: "replay-1",
  agent_definition_id: "agent-1",
  exists: true,
  suggestions: {
    agent_name: "Linked agent",
    agent_description: "",
    agent_type: "text",
    scenario_name: "scenario",
    version_name: "v1",
    ...suggestions,
  },
});

const promptErrors = (replay) => {
  const parsed = replaySessionsFormSchema.safeParse(
    getReplaySessionsFormDefaultValues(replay),
  );
  return parsed.success
    ? []
    : parsed.error.issues.filter(
        (issue) => issue.path.join(".") === "agentDefinition.prompt",
      );
};

describe("replay form agent prompt", () => {
  it("carries agent_editable into the form", () => {
    expect(
      getReplaySessionsFormDefaultValues(
        createdReplay({ agent_editable: false }),
      ).agentDefinition.editable,
    ).toBe(false);
    expect(
      getReplaySessionsFormDefaultValues(
        createdReplay({ agent_editable: true }),
      ).agentDefinition.editable,
    ).toBe(true);
  });

  it("needs no prompt when replay reuses a linked agent unchanged", () => {
    expect(promptErrors(createdReplay({ agent_editable: false }))).toEqual([]);
  });

  it("requires a prompt when the agent is editable", () => {
    expect(promptErrors(createdReplay({ agent_editable: true }))).toHaveLength(
      1,
    );
  });
});

describe("ReplaySessions common eval params", () => {
  const latencyEvalConfig = {
    name: "Latency Check",
    eval_template: {
      id: "tpl-latency",
      description: "Checks max latency",
      required_keys: ["text"],
      optional_keys: [],
      tags: ["function"],
    },
    available_models: [],
    params: { max_latency_ms: 2000 },
  };

  const plainEvalConfig = {
    name: "Plain Eval",
    eval_template: {
      id: "tpl-plain",
      description: "Plain eval without params",
      required_keys: ["text"],
      optional_keys: [],
      tags: [],
    },
    available_models: ["turing_small"],
  };

  it("formatProjectEvals preserves params and defaults missing params to {}", () => {
    const formatted = formatProjectEvals([latencyEvalConfig, plainEvalConfig]);
    expect(formatted).toHaveLength(2);
    expect(formatted[0].params).toEqual({ max_latency_ms: 2000 });
    expect(formatted[1].params).toEqual({});
  });

  it("getRunSimulationPayload forwards non-empty params and omits params when empty", () => {
    const data = {
      model: "turing_small",
      errorLocalizer: false,
      kbId: "",
      replaySessionId: "replay-1",
      createdScenario: {
        agent_definition_id: "agent-1",
        agent_definition_latest_version_id: "ver-1",
        scenario_id: "scen-1",
      },
      config: {
        mapping: { text: "response_col" },
        reasonColumn: true,
      },
    };
    const projectDetail = { name: "Support Bot" };
    const projectEvals = formatProjectEvals([
      latencyEvalConfig,
      plainEvalConfig,
    ]);

    const payload = getRunSimulationPayload(
      data,
      projectDetail,
      ["text"],
      [],
      projectEvals,
    );

    expect(payload.evaluations_config).toHaveLength(2);
    expect(payload.evaluations_config[0].config.params).toEqual({
      max_latency_ms: 2000,
    });
    expect("params" in payload.evaluations_config[1].config).toBe(false);
  });
});
