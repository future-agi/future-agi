// v2.1 g8 (header:more): the dataset page's Delete hands the dataset to the
// list's one delete (counted confirm, hidden with a 10 s Undo).
import { describe, expect, it } from "vitest";
import { deleteHandoffState, handedDeleteOf } from "../deleteHandoff";
import { deleteConfirmCopy } from "../datasetList";

describe("header Delete handoff", () => {
  it("the page's state is what the list takes", () => {
    const state = deleteHandoffState({
      id: "ds-1",
      name: "Golden",
      numberOfExperiments: 3,
    });
    expect(handedDeleteOf(state)).toEqual([
      { id: "ds-1", name: "Golden", numberOfExperiments: 3 },
    ]);
  });

  it("nothing else is a delete", () => {
    expect(handedDeleteOf(null)).toBeNull();
    expect(handedDeleteOf({})).toBeNull();
    expect(handedDeleteOf({ deleteDatasets: [] })).toBeNull();
    expect(handedDeleteOf({ deleteDatasets: [{ name: "no id" }] })).toBeNull();
  });

  it("the confirm is the list's copy: it names the experiments that go along", () => {
    const [row] = deleteHandoffState({
      id: "ds-1",
      name: "Golden",
      numberOfExperiments: 3,
    }).deleteDatasets;
    const c = deleteConfirmCopy([row]);
    expect(c.title).toBe('Delete "Golden"?');
    expect(c.body).toBe(
      "3 experiments on this dataset will be deleted too. You can undo for a few seconds.",
    );
    expect(c.blocked).toBe(false);
    expect(c.typedConfirm).toBeUndefined();
  });
});
