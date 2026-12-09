import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  KEEP_HANDOFFS,
  askLink,
  handoffBack,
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

describe("hand-off links into the Insights hub", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("opens the hub's tab with the same seed, and Observe by default", () => {
    vi.stubGlobal("sessionStorage", boundedStorage());
    const ask = { unit: "sessions", questions: [{ question: "Q?" }] };
    const hub = new URL(askLink("p1", ask, { target: "hub" }), "http://x");
    expect(hub.pathname).toBe("/dashboard/insights/p1/ask");
    expect(readHandoff(hub.searchParams.get("seed"))).toEqual(ask);
    expect(askLink("p1", ask)).toMatch(/^\/dashboard\/observe\/p1\/ask\?/);
    const report = insightsReportLink("p1", { question: "Why?" }, { target: "hub" });
    expect(report).toMatch(/^\/dashboard\/insights\/p1\/reports\?new=1&seed=/);
    expect(insightsReportLink("p1", {})).toMatch(
      /^\/dashboard\/observe\/p1\/insights\?new=1&seed=/,
    );
  });
});

describe("a seed's way back", () => {
  afterEach(() => vi.unstubAllGlobals());

  const BACK = {
    label: "Back to topic",
    href: "/dashboard/insights/p1/topics/short/t1",
    from: "From topic: Refunds",
  };

  it("rides with the seed through the stash, to Ask and to Reports", () => {
    vi.stubGlobal("sessionStorage", boundedStorage());
    const ask = { unit: "sessions", back: BACK };
    const askUrl = new URL(askLink("p1", ask, { target: "hub" }), "http://x");
    expect(readHandoff(askUrl.searchParams.get("seed")).back).toEqual(BACK);
    const report = new URL(
      insightsReportLink("p1", { question: "Why?", back: BACK }, {
        target: "hub",
      }),
      "http://x",
    );
    const seed = readHandoff(report.searchParams.get("seed"));
    expect(seed.back).toEqual(BACK);
    expect(handoffBack(seed)).toEqual(BACK);
  });

  it("is null without one, and keeps only an in-app path", () => {
    expect(handoffBack(null)).toBeNull();
    expect(handoffBack({ source: "Topics" })).toBeNull();
    expect(handoffBack({ back: { ...BACK, label: "" } })).toBeNull();
    [
      // eslint-disable-next-line no-script-url -- A script address must not become the way back.
      "javascript:alert(1)",
      "https://example.com/x",
      "//example.com/x",
      "dashboard/x",
      42,
    ].forEach((href) =>
      expect(handoffBack({ back: { ...BACK, href } })).toBeNull(),
    );
    expect(handoffBack({ back: { label: "Back", href: "/x" } })).toEqual({
      label: "Back",
      href: "/x",
      from: "",
    });
  });
});
