import { describe, expect, it } from "vitest";

import { appliedFilterChips } from "./filterChips";

const UUID = "3f2a9c1d-7b4e-4a6f-9d2c-8e1f0a5b7c3d";

// Raw ids (A6): a deep link from a run, a session, an agent or a user puts an
// id filter on the Logs page; its chip says what the filter is for and keeps
// the id behind a Copy reference action.
describe("applied filter chips for run, session, agent and user ids", () => {
  it("names the filter, not the id", () => {
    const chips = appliedFilterChips({
      runId: UUID,
      sessionId: "sess_01HZX9",
      agentId: "agt_7f3c",
      userId: "usr_42",
    });
    expect(chips.map((chip) => chip.label)).toEqual([
      "Run: this run",
      "Session: this session",
      "Agent: this agent",
      "User: this user",
    ]);
    chips.forEach((chip) => expect(chip.label).not.toContain(UUID));
  });

  it("counts several ids instead of listing them", () => {
    const [chip] = appliedFilterChips({ sessionId: "a,b,c" });
    expect(chip.label).toBe("Session: 3 sessions");
    expect(chip.reference).toBeUndefined();
  });

  it("keeps a single id as the chip's reference, for Copy reference", () => {
    const [run, key] = appliedFilterChips({ runId: UUID, apiKeyId: "key-1" });
    expect(run.reference).toEqual({ value: UUID, noun: "run" });
    expect(key.reference).toEqual({ value: "key-1", noun: "key" });
  });

  it("gives other filters no reference", () => {
    const [chip] = appliedFilterChips({ model: "gpt-4o" });
    expect(chip).toEqual({ key: "model", label: "Model: gpt-4o" });
  });
});
