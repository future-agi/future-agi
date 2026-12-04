import { describe, it, expect, vi } from "vitest";
import { renderHook } from "@testing-library/react";

import useRunPick from "../useRunPick";

type Options = Parameters<typeof useRunPick>[0];

const base = {
  scenarioIds: undefined,
  excludeIds: ["k2"],
  suiteTotal: 3,
  split: null,
  splitKeys: null,
  everyKey: null,
};

describe("useRunPick: the run plan's pick of scenarios", () => {
  it("keeps the left-out ones when the scenario version arrives after the plan opens", () => {
    const onChange = vi.fn();
    const view = renderHook((props: Options) => useRunPick(props), {
      initialProps: { ...base, onChange, suiteId: null },
    });
    view.rerender({ ...base, onChange, suiteId: "s3" });
    expect(view.result.current.leftOut).toEqual(["k2"]);
    expect(onChange).not.toHaveBeenCalled();
  });

  it("names the picked ones when the table leaves out more than it picks and every key is known", () => {
    const { result } = renderHook(() =>
      useRunPick({
        ...base,
        excludeIds: ["k1", "k2"],
        everyKey: ["k1", "k2", "k3"],
        suiteId: "s3",
      }),
    );
    expect(result.current.runIds).toEqual(["k3"]);
    expect(result.current.leftOut).toBeUndefined();
  });

  it("starts again from all of a new scenario version the user picks", () => {
    const onChange = vi.fn();
    const view = renderHook((props: Options) => useRunPick(props), {
      initialProps: { ...base, onChange, suiteId: "s3" },
    });
    view.rerender({ ...base, onChange, suiteId: "s2" });
    expect(onChange).toHaveBeenLastCalledWith(undefined, []);
  });
});
