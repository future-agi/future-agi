import { describe, expect, it, vi } from "vitest";

import {
  forgetLaunchKey,
  isRetryable,
  launchKeyOf,
  mayHaveStarted,
  isTransientCode,
  markAnswered,
  markUnanswered,
  noteListed,
  settleListed,
  unansweredOn,
} from "../askLaunch";

describe("launchKeyOf", () => {
  it("gives one request on one run the same key until it is forgotten", () => {
    const first = launchKeyOf("key-run-1", '{"q":1}');
    expect(first).toEqual(expect.any(String));
    expect(launchKeyOf("key-run-1", '{"q":1}')).toBe(first);

    forgetLaunchKey("key-run-1", '{"q":1}');
    expect(launchKeyOf("key-run-1", '{"q":1}')).not.toBe(first);
  });

  it("gives another request, or another run, its own key", () => {
    const one = launchKeyOf("key-run-2", '{"q":1}');
    expect(launchKeyOf("key-run-2", '{"q":2}')).not.toBe(one);
    expect(launchKeyOf("key-run-3", '{"q":1}')).not.toBe(one);
  });
});

describe("unansweredOn", () => {
  it("holds a run whose launch got no answer until one of its launches is answered", () => {
    expect(unansweredOn("doubt-run-1")).toBe(false);
    markUnanswered("doubt-run-1");
    expect(unansweredOn("doubt-run-1")).toBe(true);
    expect(unansweredOn("doubt-run-2")).toBe(false);
    markAnswered("doubt-run-1");
    expect(unansweredOn("doubt-run-1")).toBe(false);
  });
});

// The tab's session keeps both, so a reload (a fresh module) still holds them.
describe("after a reload", () => {
  it("keeps a run's launch key and its unanswered launch", async () => {
    const key = launchKeyOf("reload-run-1", '{"q":1}');
    markUnanswered("reload-run-1");

    vi.resetModules();
    const fresh = await import("../askLaunch");
    expect(fresh.launchKeyOf("reload-run-1", '{"q":1}')).toBe(key);
    expect(fresh.unansweredOn("reload-run-1")).toBe(true);

    fresh.forgetLaunchKey("reload-run-1", '{"q":1}');
    fresh.markAnswered("reload-run-1");
    vi.resetModules();
    const again = await import("../askLaunch");
    expect(again.launchKeyOf("reload-run-1", '{"q":1}')).not.toBe(key);
    expect(again.unansweredOn("reload-run-1")).toBe(false);
  });
});

// Storage full: reading still works, writing doesn't. The page's copy holds
// the key, so the same request keeps its key until the session takes writes.
describe("when the session can't be written", () => {
  it("keeps a run's launch key and its unanswered launch in the page", () => {
    const setItem = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("QuotaExceededError");
      });
    try {
      const key = launchKeyOf("full-run-1", '{"q":1}');
      expect(launchKeyOf("full-run-1", '{"q":1}')).toBe(key);
      markUnanswered("full-run-1");
      expect(unansweredOn("full-run-1")).toBe(true);
    } finally {
      setItem.mockRestore();
    }
    // Writable again: the page's copy is what gets written.
    const key = launchKeyOf("full-run-1", '{"q":1}');
    launchKeyOf("full-run-2", '{"q":1}');
    expect(
      JSON.parse(
        window.sessionStorage.getItem("futureagi.simulate.askLaunches"),
      ).keys[`full-run-1\n{"q":1}`],
    ).toBe(key);
  });
});

// A launch with no answer that did start shows in the run's list, newest
// first, as an ask ahead of those listed when it was sent: then nothing is in
// doubt any more.
describe("settleListed", () => {
  it("drops the run's keys and its doubt once a newer ask is listed, and names it", () => {
    const key = launchKeyOf("listed-run-1", '{"q":1}');
    markUnanswered("listed-run-1");
    noteListed("listed-run-1", ["ask-a"]);

    expect(settleListed("listed-run-1", ["ask-a"])).toBeNull();
    expect(unansweredOn("listed-run-1")).toBe(true);
    expect(launchKeyOf("listed-run-1", '{"q":1}')).toBe(key);

    expect(settleListed("listed-run-1", ["ask-new", "ask-a"])).toBe("ask-new");
    expect(unansweredOn("listed-run-1")).toBe(false);
    expect(launchKeyOf("listed-run-1", '{"q":1}')).not.toBe(key);
  });

  it("takes the first ask listed on a run that listed none when the launch was lost", () => {
    markUnanswered("listed-run-3");
    noteListed("listed-run-3", []);
    expect(settleListed("listed-run-3", ["ask-new"])).toBe("ask-new");
    expect(unansweredOn("listed-run-3")).toBe(false);
  });

  it("settles nothing on older asks: a page loaded with Show older lists them behind the noted ones", () => {
    const key = launchKeyOf("listed-run-4", '{"q":1}');
    markUnanswered("listed-run-4");
    noteListed("listed-run-4", ["ask-b", "ask-a"]);

    expect(
      settleListed("listed-run-4", ["ask-b", "ask-a", "ask-older"]),
    ).toBeNull();
    expect(unansweredOn("listed-run-4")).toBe(true);
    expect(launchKeyOf("listed-run-4", '{"q":1}')).toBe(key);
  });

  it("settles nothing for a run whose list was never noted", () => {
    markUnanswered("listed-run-2");
    expect(settleListed("listed-run-2", ["ask-new"])).toBeNull();
    expect(unansweredOn("listed-run-2")).toBe(true);
  });
});

describe("isTransientCode", () => {
  it.each([
    ["evidence_unavailable", true],
    ["credit_check_unavailable", true],
    ["not_finished", true],
    ["AGENT_EVALUATOR_UNAVAILABLE", false],
    ["too_long", false],
    [undefined, false],
  ])("%s", (code, expected) => {
    expect(isTransientCode(code)).toBe(expected);
  });
});

describe("mayHaveStarted", () => {
  it.each([
    ["no answer came back", { message: "Network Error" }, true],
    ["the server failed", { statusCode: 502, code: "bad_gateway" }, true],
    ["the server refused it", { statusCode: 409, code: "cost_changed" }, false],
    ["too many requests", { statusCode: 429, code: "throttled" }, false],
    ["a field error", { statusCode: 400, code: "invalid" }, false],
  ])("%s: %s", (_, failure, expected) => {
    expect(mayHaveStarted(failure)).toBe(expected);
  });
});

describe("isRetryable", () => {
  it.each([
    ["no answer came back", { message: "Network Error" }, true],
    ["the server failed", { statusCode: 500, code: "server_error" }, true],
    ["too many requests", { statusCode: 429, code: "throttled" }, true],
    [
      "parts not readable yet",
      { statusCode: 409, code: "evidence_unavailable" },
      true,
    ],
    [
      "billing didn't answer",
      { statusCode: 409, code: "credit_check_unavailable" },
      true,
    ],
    [
      "the run isn't finished yet",
      { statusCode: 409, code: "not_finished" },
      true,
    ],
    [
      "the evaluator is missing",
      { statusCode: 409, code: "AGENT_EVALUATOR_UNAVAILABLE" },
      false,
    ],
    ["a field error", { statusCode: 400, code: "invalid" }, false],
  ])("%s", (_, failure, expected) => {
    expect(isRetryable(failure)).toBe(expected);
  });
});
