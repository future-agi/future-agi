import { describe, expect, it, vi } from "vitest";
import { versionNoteOf } from "../../resultsColumns";
import { olderRunsOf } from "../evalVersionText";

const V1 = "00000000-0000-0000-0000-000000000001";
const V2 = "00000000-0000-0000-0000-000000000002";

const definition = {
  versions: { a: V1, b: V2 },
  version_labels: { a: "v1", b: "v2" },
  latest_version: "v2",
  outdated_runs: ["a"],
};

describe("Immutable evaluation version labels", () => {
  it("uses the separate labels while preserving UUID identities", () => {
    expect(olderRunsOf(definition, { a: "#1", b: "#2" })).toEqual([
      { runId: "a", version: "v1", label: "#1" },
    ]);
    expect(definition.versions).toEqual({ a: V1, b: V2 });
  });

  it("does not announce a newer version with the same definition", () => {
    expect(olderRunsOf({ ...definition, outdated_runs: [] })).toEqual([]);
  });

  it("uses labels for a refused comparison action without rewriting its UUIDs", () => {
    const entry = {
      not_comparable_reason: "eval_versions_differ",
      versions_compared: { run: V1, baseline: V2 },
    };
    const rescoreOn = vi.fn();
    const note = versionNoteOf(entry, {
      runId: "a",
      baseId: "b",
      runLabel: "#1",
      baseLabel: "#2",
      latest: "v2",
      versionLabels: definition.version_labels,
      rescoreOn,
    });
    expect(note.label).toBe("Not compared");
    expect(note.actionLabel).toBe("Re-score #1 on v2");
    note.onAction();
    expect(rescoreOn).toHaveBeenCalledTimes(1);
    expect(rescoreOn).toHaveBeenCalledWith("a", "v2");
    expect(entry.versions_compared).toEqual({ run: V1, baseline: V2 });
  });
});
