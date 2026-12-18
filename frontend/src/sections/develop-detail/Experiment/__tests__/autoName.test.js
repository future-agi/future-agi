import { describe, expect, it } from "vitest";
import { runNameFor } from "src/sections/common/RunSources/sourceModel";
import { autoName } from "../RunExperiment";

const card = (entryName, kind = "harness") => ({
  targetType: kind,
  name: entryName,
  runName: entryName,
  r4: { kind, entryName },
});

describe("IT-R2 G1 P4 · names you chose stay", () => {
  it("suggests a short name: dataset · day month", () => {
    const now = Date.UTC(2026, 10, 22, 12);
    const runs = [
      card("Claude Code"),
      card("Codex CLI"),
      card("Custom TypeScript", "code"),
    ];
    expect(autoName(runs, { datasetName: "Support tickets", now })).toBe(
      "Support tickets · 22 Nov",
    );
    expect(
      autoName(runs, { datasetName: "Support ops tasks · sandbox", now }),
    ).toBe("Support ops tasks · sandbox · 22 Nov");
    expect(autoName([], { now })).toBeNull();
  });

  it("keeps a long dataset name whole, date after it", () => {
    const now = Date.UTC(2026, 10, 2, 12);
    const name = autoName([card("Claude Code")], {
      datasetName: "Customer support escalation transcripts for Q4 review",
      now,
    });
    expect(name).toBe(
      "Customer support escalation transcripts for Q4 review · 2 Nov",
    );
  });

  it("names the run when there is no dataset name", () => {
    const now = Date.UTC(2026, 10, 22, 12);
    expect(autoName([card("Claude Code")], { now })).toBe(
      "New experiment · 22 Nov",
    );
  });

  it("a run picked from a saved agent is named by it", () => {
    expect(
      runNameFor({ entryId: "claude_code", savedName: "Repo fixer" }),
    ).toBe("Repo fixer · Claude Code");
    // dataset integration FE-0: the voice entries are gone, so a voice id names nothing
    expect(runNameFor({ entryId: "livekit" })).toBe("");
  });
});
