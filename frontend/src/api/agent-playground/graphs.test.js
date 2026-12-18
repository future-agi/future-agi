import { describe, it, expect } from "vitest";
import { mapGraphToAgent } from "./graphs";

describe("mapGraphToAgent", () => {
  it("carries the saved max parallel steps", () => {
    const agent = mapGraphToAgent({
      id: "g1",
      name: "Agent",
      max_concurrent_nodes: 3,
      active_version: { id: "v1", version_number: 2, status: "active" },
    });
    expect(agent).toMatchObject({
      id: "g1",
      version_id: "v1",
      max_concurrent_nodes: 3,
      is_draft: false,
    });
  });
});
