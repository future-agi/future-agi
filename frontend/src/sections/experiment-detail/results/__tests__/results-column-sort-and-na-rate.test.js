// A launch build's column menu: the sort entries of a human or system column
// are on once the read's contract takes a sort pattern, and N/A rate is on
// for an evaluation that answers N/A once the contract lists it.
import * as zod from "zod";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import { buildGroupMenu } from "../groupMenu";

const contract = vi.hoisted(() => ({ sort: null, agg: null }));

vi.mock("src/generated/api-contracts/api.zod", async (importOriginal) => {
  const actual = await importOriginal();
  const real = actual.DatasetResultsReadQueryParams;
  return {
    ...actual,
    DatasetResultsReadQueryParams: {
      ...real,
      shape: {
        ...real.shape,
        get sort() {
          return contract.sort;
        },
        get agg() {
          return contract.agg;
        },
      },
    },
  };
});

const B = "run-b";
const LABELS = ["Sort by biggest regression", "Sort by biggest improvement"];
const pattern = () => zod.string().max(256).default("order");
const aggs = (list) => zod.enum(list).default("mean");

const menuOf = (group, sortBy = () => {}, setAgg = () => {}) =>
  buildGroupMenu(group, {
    agg: "run",
    setAgg,
    firstCandidate: B,
    multiRun: true,
    showReasons: false,
    toggleReasons: () => {},
    hide: () => {},
    sortBy,
  });

const GROUPS = [
  [
    "human",
    {
      key: "human:quality",
      kind: "human",
      def: { key: "human:quality", name: "Quality", output_type: "score" },
    },
  ],
  [
    "system",
    {
      key: "ops:latency",
      kind: "system",
      def: { key: "ops:latency", name: "Wall time", output_type: "float" },
    },
  ],
];

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true });
  contract.sort = pattern();
  contract.agg = aggs(["mean"]);
});
afterEach(() => setLaunchOverrideForTest(null));

describe("Sorting a human or system column by one run's difference in a launch build", () => {
  it.each(GROUPS)(
    "is on for a %s column and sends the column's own sort",
    (_, group) => {
      const sortBy = vi.fn();
      const items = menuOf(group, sortBy).filter((i) =>
        LABELS.includes(i.label),
      );
      expect(items.map((i) => i.label)).toEqual(LABELS);
      for (const item of items) {
        expect(item.disabled).toBeFalsy();
        expect(item.secondary).toBeUndefined();
        item.onClick();
      }
      expect(sortBy.mock.calls.map(([s]) => s)).toEqual([
        `delta:${group.key}:${B}:asc`,
        `delta:${group.key}:${B}:desc`,
      ]);
    },
  );

  it.each(GROUPS)(
    "stays off for a %s column while the contract lists fixed choices",
    (_, group) => {
      contract.sort = zod.enum(["order", "-order"]).default("order");
      const sortBy = vi.fn();
      for (const item of menuOf(group, sortBy).filter((i) =>
        LABELS.includes(i.label),
      )) {
        expect(item.disabled).toBe(true);
        expect(item.secondary).toBe(NOT_IN_RELEASE);
        item.onClick();
      }
      expect(sortBy).not.toHaveBeenCalled();
    },
  );
});

describe("N/A rate for an evaluation that answers N/A in a launch build", () => {
  const evalGroup = {
    key: "eval:correctness",
    kind: "eval",
    def: {
      key: "eval:correctness",
      name: "Correctness",
      output_type: "score",
      runs: [B],
      answers_na: true,
    },
  };
  const naItem = (setAgg) =>
    menuOf(evalGroup, () => {}, setAgg).find((i) => i.label === "N/A rate");

  it("is on once the contract lists it, and sets the aggregate", () => {
    contract.agg = aggs(["mean", "median", "na_rate"]);
    const setAgg = vi.fn();
    const item = naItem(setAgg);
    expect(item.disabled).toBeFalsy();
    expect(item.secondary).toBeUndefined();
    item.onClick();
    expect(setAgg).toHaveBeenCalledWith("na_rate");
  });

  it("stays off while the contract does not list it", () => {
    const setAgg = vi.fn();
    const item = naItem(setAgg);
    expect(item.disabled).toBe(true);
    item.onClick();
    expect(setAgg).not.toHaveBeenCalled();
  });
});
