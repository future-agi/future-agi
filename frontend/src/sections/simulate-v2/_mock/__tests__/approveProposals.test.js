import { describe, expect, it } from "vitest";
import { approveProposalsPatch } from "../approveProposals";

const state = {
  scenarios: [
    { id: "a", proposed: { source: "chat" } },
    { id: "b", proposed: { source: "chat" }, blocked: { gate: "data" } },
    { id: "c" },
  ],
};

describe("approveProposalsPatch", () => {
  it("adds waiting proposals and leaves blocked ones as drafts", () => {
    const { rows, patch } = approveProposalsPatch(state, ["a", "b"], "Vel");
    expect(rows.map((r) => r.id)).toEqual(["a"]);
    const byId = Object.fromEntries(patch.scenarios.map((r) => [r.id, r]));
    expect(byId.a.proposed).toBeUndefined();
    expect(byId.b.proposed).toBeTruthy();
    expect(byId.c).toEqual({ id: "c" });
  });
  it("does nothing when none are waiting", () => {
    expect(approveProposalsPatch(state, ["c"], "Vel").patch).toBeNull();
  });
});
