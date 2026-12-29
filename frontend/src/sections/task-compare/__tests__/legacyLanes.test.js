import { describe, expect, it } from "vitest";
import {
  isOffMatrixId,
  orderLanes,
  railRunIds,
  resolveBaseline,
  selectionOf,
} from "../workspaceModel";

const A = "legacy:00000000-0000-4000-8000-000000000001";
const B = "legacy:00000000-0000-4000-8000-000000000002";

describe("lanes of experiments that predate runs", () => {
  it("are not runs of the matrix", () => {
    expect(isOffMatrixId(A)).toBe(true);
    expect(isOffMatrixId("session:abc")).toBe(true);
    expect(isOffMatrixId("run-1")).toBe(false);
  });

  it("never become the baseline, which is a run", () => {
    expect(resolveBaseline([A, "run-1"], null, null)).toBe("run-1");
    expect(resolveBaseline([A, B], null, null)).toBeNull();
    expect(orderLanes([A, "run-1"], null)).toEqual(["run-1", A]);
    expect(orderLanes([A, B], null)).toEqual([A, B]);
  });

  it("stay out of the rail's runs and the selection", () => {
    expect(railRunIds({ urlIds: [A, B], laneIds: [A, B] })).toEqual([]);
    expect(selectionOf({ lanes: [A, B] })).toEqual([]);
  });
});
