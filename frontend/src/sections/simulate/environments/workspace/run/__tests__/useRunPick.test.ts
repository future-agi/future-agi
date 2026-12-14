import { describe, it, expect, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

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

  it("starts a new scenario version from all of it, then leaves out again only the left-out ones it has", () => {
    const onChange = vi.fn();
    const view = renderHook((props: Options) => useRunPick(props), {
      initialProps: { ...base, onChange, suiteId: "s3" },
    });
    view.rerender({ ...base, onChange, suiteId: "s2" });
    expect(onChange).toHaveBeenLastCalledWith(undefined, []);
    const s2 = { ...base, onChange, suiteId: "s2", listSettled: true };
    view.rerender({ ...s2, everyKey: ["k1", "k2", "k3", "k4"] });
    expect(onChange).toHaveBeenLastCalledWith(undefined, ["k2"]);

    view.rerender({ ...s2, suiteId: "s1", everyKey: ["k1", "k3"] });
    expect(view.result.current.runAll).toBe(true);
  });

  it("brings back the last version's pick on switching back to it unchanged, but not after a change by hand", () => {
    const onChange = vi.fn();
    const view = renderHook((props: Options) => useRunPick(props), {
      initialProps: { ...base, onChange, suiteId: "s3" },
    });
    view.rerender({ ...base, onChange, suiteId: "s2" });
    view.rerender({ ...base, onChange, suiteId: "s3" });
    expect(onChange).toHaveBeenLastCalledWith(undefined, ["k2"]);

    view.rerender({ ...base, onChange, suiteId: "s2" });
    act(() => view.result.current.tick("k1"));
    view.rerender({ ...base, onChange, suiteId: "s3" });
    expect(onChange).toHaveBeenLastCalledWith(undefined, []);
  });

  it("names a whole pick on a version the table doesn't show, once its every key is known", () => {
    const onChange = vi.fn();
    renderHook(() =>
      useRunPick({
        ...base,
        excludeIds: [],
        onChange,
        suiteId: "s2",
        nameAll: true,
        listSettled: true,
        everyKey: ["k1", "k3"],
      }),
    );
    expect(onChange).toHaveBeenLastCalledWith(["k1", "k3"], undefined);
  });
});
