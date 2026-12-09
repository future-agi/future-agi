import { describe, expect, it } from "vitest";
import { firstRunOf } from "../runCompare";

const run = (id, ordinal, version, extra = {}) => ({
  id,
  ordinal,
  version,
  finishedAt: "2026-12-01T00:00:00Z",
  tasks: [{ status: "passed" }],
  ...extra,
});
const v = (r) => r.version;

describe("firstRunOf", () => {
  const runs = [
    run("a", 1, "env v1"),
    run("b", 2, "env v1"),
    run("c", 3, "env v2"),
    run("d", 4, "env v1"),
    run("e", 5, "env v2"),
  ];
  it("reads every later run against the first on the same version", () => {
    expect(firstRunOf(runs, runs[1], v)?.id).toBe("a");
    expect(firstRunOf(runs, runs[3], v)?.id).toBe("a");
    expect(firstRunOf(runs, runs[4], v)?.id).toBe("c");
  });
  it("gives the first run on a version no baseline", () => {
    expect(firstRunOf(runs, runs[0], v)).toBeNull();
    expect(firstRunOf(runs, runs[2], v)).toBeNull();
  });
  it("skips unfinished runs", () => {
    const list = [run("x", 1, "env v1", { finishedAt: null }), run("y", 2, "env v1"), run("z", 3, "env v1")];
    expect(firstRunOf(list, list[2], v)?.id).toBe("y");
  });
});

import { unfinishedCallsOf } from "../runCompare";

describe("unfinishedCallsOf", () => {
  it("counts calls a finished run never got to the end of", () => {
    const r = {
      finishedAt: "2026-12-01T00:00:00Z",
      repeats: 2,
      tasks: [{ status: "passed" }, { status: "error" }, { status: "flaky" }, { status: "timeout" }, { status: "unmeasured" }, { status: "failed", pulled: true }],
    };
    expect(unfinishedCallsOf(r)).toEqual({ count: 4, total: 10 });
  });
  it("is null when every call finished, or the run is still going", () => {
    expect(unfinishedCallsOf({ finishedAt: "x", tasks: [{ status: "passed" }] })).toBeNull();
    expect(unfinishedCallsOf({ tasks: [{ status: "error" }] })).toBeNull();
  });
});
