import { describe, expect, it } from "vitest";
import { readR2Params } from "../../analysisLinks";
import { readWorkbench } from "../workbenchModel";
import {
  columnsFor,
  runAxisValues,
  runMetadataAxes,
} from "../workbenchPivot";

const runs = [
  { run_id: "a", label: "A", metadata: { team: "x", n: 3 }, config: {} },
  { run_id: "b", label: "B", metadata: { team: "y" }, config: {} },
  { run_id: "c", label: "C", metadata: { team: "x" }, config: {} },
];

describe("run metadata axis", () => {
  it("runAxisValues offers a run's metadata keys", () => {
    const v = runAxisValues(runs[0]);
    expect(v["meta:team"]).toBe("x");
    expect(v["meta:n"]).toBe("3");
  });
  it("lists the metadata axes across runs", () => {
    expect(runMetadataAxes(runs).map((o) => o.key)).toEqual([
      "meta:n",
      "meta:team",
    ]);
  });
  it("columnsFor groups runs by a metadata key", () => {
    const cols = columnsFor(runs, "meta:team");
    expect(cols.map((c) => [c.key, c.runIds])).toEqual([
      ["x", ["a", "c"]],
      ["y", ["b"]],
    ]);
  });
  it("a run without the key falls in Not set", () => {
    const cols = columnsFor(runs, "meta:n");
    expect(cols.map((c) => c.key)).toEqual(["3", "Not set"]);
  });
  it("readR2Params and readWorkbench preserve a meta:<key> column axis from the URL", () => {
    expect(readR2Params("view=workbench&cols=meta:team").cols).toBe("meta:team");
    expect(readWorkbench("view=workbench&cols=meta:team").cols).toBe("meta:team");
    expect(readR2Params("cols=meta:git.sha").cols).toBe("meta:git.sha");
    expect(readR2Params("cols=meta:").cols).toBe("run");
    expect(readR2Params("cols=bogus").cols).toBe("run");
  });
});
