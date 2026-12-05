import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  HUB_TARGET,
  KEEP_HANDOFFS,
  askLink,
  insightsReportLink,
  readHandoff,
  stashHandoff,
} from "../observeHandoff";

// A session storage holding at most `capacity` characters.
function boundedStorage(capacity = Infinity) {
  const items = new Map();
  const size = () =>
    [...items].reduce((n, [k, v]) => n + k.length + v.length, 0);
  return {
    get length() {
      return items.size;
    },
    key: (i) => [...items.keys()][i] ?? null,
    getItem: (key) => (items.has(key) ? items.get(key) : null),
    setItem: (key, value) => {
      const next = String(value);
      if (size() + key.length + next.length > capacity) {
        const error = new Error("QuotaExceededError");
        error.name = "QuotaExceededError";
        throw error;
      }
      items.set(key, next);
    },
    removeItem: (key) => items.delete(key),
  };
}

describe("hand-offs in session storage", () => {
  let now = 1_800_000_000_000;
  beforeEach(() => {
    vi.spyOn(Date, "now").mockImplementation(() => (now += 1000));
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("keeps the newest few, still readable on a reload", () => {
    vi.stubGlobal("sessionStorage", boundedStorage());
    const keys = Array.from({ length: KEEP_HANDOFFS + 5 }, (_, i) =>
      stashHandoff({ n: i }),
    );
    expect(sessionStorage.length).toBe(KEEP_HANDOFFS);
    expect(readHandoff(keys.at(-1))).toEqual({ n: KEEP_HANDOFFS + 4 });
    expect(readHandoff(keys.at(-1))).toEqual({ n: KEEP_HANDOFFS + 4 });
    expect(readHandoff(keys[0])).toBeNull();
  });

  it("makes room when the storage is full instead of failing every hand-off", () => {
    const ids = Array.from({ length: 300 }, (_, i) => `row-${i}`);
    vi.stubGlobal("sessionStorage", boundedStorage(12_000));
    let last;
    for (let i = 0; i < 6; i += 1) last = stashHandoff({ i, ids });
    expect(readHandoff(last)).toEqual({ i: 5, ids });
  });
});

describe("the hand-offs' target", () => {
  beforeEach(() => {
    vi.stubGlobal("sessionStorage", boundedStorage());
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const parse = (link) => {
    const url = new URL(link, "http://localhost");
    return { path: url.pathname, params: url.searchParams };
  };

  it("opens the Observe tabs by default, as before", () => {
    const ask = parse(askLink("p1", { unit: "sessions", label: "x" }));
    expect(ask.path).toBe("/dashboard/observe/p1/ask");
    expect([...ask.params.keys()]).toEqual(["new", "seed", "unit", "tab"]);
    expect(ask.params.get("unit")).toBe("sessions");
    expect(ask.params.get("tab")).toBe("sessions");
    const report = parse(insightsReportLink("p1", { question: "Why?" }));
    expect(report.path).toBe("/dashboard/observe/p1/insights");
    expect([...report.params.keys()]).toEqual(["new", "seed"]);
  });

  it("opens the hub's Ask and Reports with the same seed for the hub target", () => {
    const seed = { unit: "traces", label: "Whole project" };
    const ask = parse(askLink("p1", seed, { target: HUB_TARGET }));
    expect(ask.path).toBe("/dashboard/insights/p1/ask");
    expect(ask.params.get("new")).toBe("1");
    expect(ask.params.get("unit")).toBe("traces");
    expect(readHandoff(ask.params.get("seed"))).toEqual(seed);

    const question = { question: "What changed?", unit: "traces" };
    const report = parse(
      insightsReportLink("p1", question, { target: HUB_TARGET }),
    );
    expect(report.path).toBe("/dashboard/insights/p1/reports");
    expect(report.params.get("new")).toBe("1");
    expect(readHandoff(report.params.get("seed"))).toEqual(question);
  });

  it("ignores a target it does not know", () => {
    expect(parse(askLink("p1", {}, { target: "elsewhere" })).path).toBe(
      "/dashboard/observe/p1/ask",
    );
  });
});
