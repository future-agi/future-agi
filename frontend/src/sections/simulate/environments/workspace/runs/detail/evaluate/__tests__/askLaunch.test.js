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
  requestOfAsk,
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
// first, as an ask ahead of those listed when it was sent, asking what it
// asked: then nothing is in doubt any more.
const ASKED = {
  selection: { kind: "runs" },
  questions: [
    {
      question: "Was the caller upset?",
      answer_type: "yes_no",
      kinds: ["transcript"],
    },
  ],
};
const EVALUATED = {
  selection: { kind: "calls", call_ids: ["c1"], note: "Failed trials" },
  questions: [
    {
      configured_eval: { name: "Tone check", eval_config_id: "cfg-1" },
      mapping: { output: "transcript", input: "scenario" },
    },
  ],
};
// The list's summary of an ask, as the server shows it.
const listedAsk = (id, questions, selection_kind = "runs", note = "") => ({
  id,
  selection_kind,
  note,
  questions,
});
const typedAsk = (id, name) =>
  listedAsk(id, [{ name, kinds: ["transcript"], configured_eval: null }]);
const listedOf = (...asks) => asks.map((ask) => [ask.id, requestOfAsk(ask)]);
const lose = (run, body) => {
  const key = launchKeyOf(run, JSON.stringify(body));
  markUnanswered(run, JSON.stringify(body));
  return key;
};

describe("settleListed", () => {
  it("drops the run's keys and its doubt once a newer ask of the same request is listed, and names it", () => {
    const key = lose("listed-run-1", ASKED);
    const earlier = typedAsk("ask-a", "Was the caller upset?");
    noteListed("listed-run-1", ["ask-a"]);

    expect(settleListed("listed-run-1", listedOf(earlier))).toBeNull();
    expect(unansweredOn("listed-run-1")).toBe(true);
    expect(launchKeyOf("listed-run-1", JSON.stringify(ASKED))).toBe(key);

    const started = typedAsk("ask-new", "Was the caller upset?");
    expect(settleListed("listed-run-1", listedOf(started, earlier))).toBe(
      "ask-new",
    );
    expect(unansweredOn("listed-run-1")).toBe(false);
    expect(launchKeyOf("listed-run-1", JSON.stringify(ASKED))).not.toBe(key);
  });

  it("takes the first ask of the request listed on a run that listed none when the launch was lost", () => {
    lose("listed-run-3", ASKED);
    noteListed("listed-run-3", []);
    expect(
      settleListed(
        "listed-run-3",
        listedOf(typedAsk("ask-new", "Was the caller upset?")),
      ),
    ).toBe("ask-new");
    expect(unansweredOn("listed-run-3")).toBe(false);
  });

  it("settles nothing on another request's ask, such as another person's, and keeps the key", () => {
    const key = lose("listed-run-5", ASKED);
    noteListed("listed-run-5", []);

    const theirs = typedAsk("ask-theirs", "Did the caller say goodbye?");
    expect(settleListed("listed-run-5", listedOf(theirs))).toBeNull();
    expect(unansweredOn("listed-run-5")).toBe(true);
    expect(launchKeyOf("listed-run-5", JSON.stringify(ASKED))).toBe(key);

    // Listed later, the lost launch's own ask still settles it.
    const mine = typedAsk("ask-mine", "Was the caller upset?");
    expect(settleListed("listed-run-5", listedOf(mine, theirs))).toBe(
      "ask-mine",
    );
  });

  it("matches an evaluation by its name, its mapping and the trials it read", () => {
    lose("listed-run-6", EVALUATED);
    noteListed("listed-run-6", []);
    const evaluated = (id, mapping, note = "Failed trials") =>
      listedAsk(
        id,
        [
          {
            name: "Tone check",
            configured_eval: { name: "Tone check", mapping },
          },
        ],
        "calls",
        note,
      );

    expect(
      settleListed(
        "listed-run-6",
        listedOf(
          evaluated("ask-mapped-else", {
            output: "transcript",
            input: "transcript",
          }),
          evaluated(
            "ask-passed",
            { output: "transcript", input: "scenario" },
            "Passed trials",
          ),
        ),
      ),
    ).toBeNull();
    expect(
      settleListed(
        "listed-run-6",
        listedOf(
          evaluated("ask-same", { input: "scenario", output: "transcript" }),
        ),
      ),
    ).toBe("ask-same");
  });

  it("settles nothing on older asks: a page loaded with Show older lists them behind the noted ones", () => {
    const key = lose("listed-run-4", ASKED);
    noteListed("listed-run-4", ["ask-b", "ask-a"]);

    expect(
      settleListed(
        "listed-run-4",
        listedOf(
          typedAsk("ask-b", "Did the caller say goodbye?"),
          typedAsk("ask-a", "Did the caller say goodbye?"),
          typedAsk("ask-older", "Was the caller upset?"),
        ),
      ),
    ).toBeNull();
    expect(unansweredOn("listed-run-4")).toBe(true);
    expect(launchKeyOf("listed-run-4", JSON.stringify(ASKED))).toBe(key);
  });

  it("settles nothing for a run whose list was never noted", () => {
    lose("listed-run-2", ASKED);
    expect(
      settleListed(
        "listed-run-2",
        listedOf(typedAsk("ask-new", "Was the caller upset?")),
      ),
    ).toBeNull();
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
