import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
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

// With the Insights hub on it is the only home of Ask and Reports, so a
// hand-off with no target opens the hub; with it off, Observe's pages.
describe("where a hand-off opens", () => {
  const parse = (link) => new URL(link, "http://app.test");
  const seedOf = (link) => readHandoff(parse(link).searchParams.get("seed"));
  const view = "/dashboard/observe/p1/llm-tracing?tab=traces&from=7D";

  beforeEach(() => {
    vi.stubGlobal("sessionStorage", boundedStorage());
    window.history.replaceState(null, "", view);
  });
  afterEach(() => {
    setInsightsHubOverride(null);
    window.history.replaceState(null, "", "/");
    vi.unstubAllGlobals();
  });

  it("opens Observe's Ask and Insights while the hub is off", () => {
    setInsightsHubOverride(false);
    const ask = parse(askLink("p1", { unit: "sessions" }));
    expect(ask.pathname).toBe("/dashboard/observe/p1/ask");
    expect(ask.searchParams.get("tab")).toBe("sessions");
    expect(seedOf(askLink("p1", { unit: "sessions" })).back).toBeUndefined();
    const report = parse(insightsReportLink("p1", { unit: "traces" }));
    expect(report.pathname).toBe("/dashboard/observe/p1/insights");
    expect(seedOf(report.href).back).toBeUndefined();
  });

  it("opens the hub's Ask and Reports while the hub is on", () => {
    setInsightsHubOverride(true);
    const ask = parse(askLink("p1", { unit: "sessions" }));
    expect(ask.pathname).toBe("/dashboard/insights/p1/ask");
    expect(ask.searchParams.get("unit")).toBe("sessions");
    expect(ask.searchParams.get("new")).toBe("1");
    // Only Observe's tab bar reads `tab`.
    expect(ask.searchParams.has("tab")).toBe(false);
    const report = parse(insightsReportLink("p1", { unit: "traces" }));
    expect(report.pathname).toBe("/dashboard/insights/p1/reports");
    expect(report.searchParams.get("new")).toBe("1");
  });

  it("opens the hub when asked to, whatever the flag", () => {
    setInsightsHubOverride(false);
    expect(
      parse(askLink("p1", { unit: "traces" }, { target: HUB_TARGET }))
        .pathname,
    ).toBe("/dashboard/insights/p1/ask");
    expect(
      parse(insightsReportLink("p1", {}, { target: HUB_TARGET })).pathname,
    ).toBe("/dashboard/insights/p1/reports");
  });

  it("carries the way back to the Observe view it left", () => {
    setInsightsHubOverride(true);
    expect(seedOf(askLink("p1", { unit: "sessions" })).back).toEqual({
      label: "Back to Sessions",
      href: view,
      from: "From Sessions",
    });
    expect(seedOf(insightsReportLink("p1", { unit: "users" })).back).toEqual({
      label: "Back to Users",
      href: view,
      from: "From Users",
    });
    expect(seedOf(insightsReportLink("p1", {})).back.label).toBe(
      "Back to Traces",
    );
  });

  it("keeps a way back the seed already names", () => {
    setInsightsHubOverride(true);
    const back = { label: "Back to topic", href: "/dashboard/x", from: "T" };
    expect(seedOf(askLink("p1", { unit: "traces", back })).back).toEqual(back);
  });

  it("adds no way back when it does not start in an Observe view", () => {
    setInsightsHubOverride(true);
    window.history.replaceState(null, "", "/dashboard/insights/p1/ask?run=r1");
    expect(seedOf(insightsReportLink("p1", { unit: "traces" })).back).toBe(
      undefined,
    );
  });
});
