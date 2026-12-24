import { describe, expect, it } from "vitest";

import {
  getReplaySessionsFormDefaultValues,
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
