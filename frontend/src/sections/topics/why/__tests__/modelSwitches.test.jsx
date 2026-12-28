import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const read = vi.hoisted(() => ({ summary: null, asked: [] }));
vi.mock("../whyEntry", () => ({
  useChangesSummary: (projectId) => {
    read.asked.push(projectId);
    return { summary: read.summary };
  },
}));

import {
  modelSwitches,
  shortSwitch,
  useModelSwitches,
  withSwitches,
} from "../modelSwitches";
import { releasesText } from "../releaseMarkers";

const AT = "2026-12-16T01:00:00Z";
const SWITCH = {
  id: "model:openai/gpt-3.5-turbo-0613:20261216T0100",
  kind: "model",
  label: "gpt-3.5-turbo-0301 → gpt-3.5-turbo-0613",
  at: AT,
  replaces: "openai/gpt-3.5-turbo-0301",
};
const ARRIVAL = { ...SWITCH, id: "a", label: "openai/o9", replaces: "" };
const mark = (name, at) => ({ id: name, name, t: Date.parse(at) });

beforeEach(() => {
  read.summary = null;
  read.asked = [];
});

describe("model switches as chart marks", () => {
  it("takes the changes in which one model replaced another", () => {
    const stop = { ...SWITCH, id: "s", label: "Switch away from openai/x" };
    // As the summary lists it, and as an explanation saved it.
    const saved = { ...SWITCH, id: "e", diff: { replaces: "openai/x" } };
    delete saved.replaces;
    const events = [SWITCH, ARRIVAL, { ...stop, replaces: "" }, saved];
    expect(modelSwitches(events).map((change) => change.id)).toEqual([
      SWITCH.id,
      "e",
    ]);
    expect(modelSwitches(null)).toEqual([]);
  });

  it("cuts a new model to what tells it apart only when they share most", () => {
    expect(shortSwitch(SWITCH.label)).toBe("gpt-3.5-turbo-0301 → 0613");
    for (const whole of [
      "gpt-4o → gpt-5.1",
      "claude-haiku-5-5 → claude-haiku-6",
      "openai/gpt-4o → anthropic/claude-5",
      "gpt-5.1 → gpt-5.1-mini",
    ]) {
      expect(shortSwitch(whole)).toBe(whole);
    }
  });

  it("is one mark with a release shipped the same day", () => {
    const change = mark("gpt-4o → gpt-5.1", AT);
    const release = mark("v1.4.2", "2026-12-16T09:00:00Z");
    const other = mark("v1.5.0", "2026-12-18T09:00:00Z");
    expect(withSwitches([release, other], [change])).toEqual([
      { ...release, name: "v1.4.2 + gpt-4o → gpt-5.1", model: true },
      other,
    ]);
    const alone = withSwitches([other], [change, change]);
    expect(alone).toEqual([{ ...change, model: true }, other]);
    expect(releasesText(alone)).toBe(
      "Changes: gpt-4o → gpt-5.1 on Dec 16, v1.5.0 on Dec 18",
    );
  });

  it("marks the ones inside a chart's days, from the summary already read", () => {
    read.summary = { events: [SWITCH, ARRIVAL] };
    const days = { start: "2026-12-10T00:00:00Z", end: "2026-12-24T00:00:00Z" };
    const { result } = renderHook(() => useModelSwitches("p1", days));
    expect(result.current).toEqual([
      { id: SWITCH.id, name: "gpt-3.5-turbo-0301 → 0613", t: Date.parse(AT) },
    ]);
    expect(read.asked).toEqual(["p1"]);
    const after = { ...days, start: "2026-12-17T00:00:00Z" };
    expect(
      renderHook(() => useModelSwitches("p1", after)).result.current,
    ).toEqual([]);
    read.summary = null;
    expect(renderHook(() => useModelSwitches("p1")).result.current).toEqual([]);
  });
});
