import { describe, expect, it } from "vitest";
import { buildSimAgentObsMap } from "../simAgentObsMap";

describe("buildSimAgentObsMap", () => {
  it("maps snake_case simulation-agents API fields to observability projects", () => {
    const map = buildSimAgentObsMap([
      {
        id: "agent-1",
        name: "Support Bot",
        observability_project_id: "proj-1",
        observability_project_name: "Support Prod",
      },
      {
        id: "agent-2",
        name: "Unlinked Bot",
        observability_project_id: null,
        observability_project_name: null,
      },
    ]);
    expect(map).toEqual({
      "agent-1": {
        projectId: "proj-1",
        projectName: "Support Prod",
        agentName: "Support Bot",
      },
    });
  });

  it("also accepts camelCase keys for backwards compatibility", () => {
    const map = buildSimAgentObsMap([
      {
        id: "agent-3",
        name: "Camel Bot",
        observabilityProjectId: "proj-3",
        observabilityProjectName: "Camel Prod",
      },
    ]);
    expect(map["agent-3"]).toEqual({
      projectId: "proj-3",
      projectName: "Camel Prod",
      agentName: "Camel Bot",
    });
  });
});
