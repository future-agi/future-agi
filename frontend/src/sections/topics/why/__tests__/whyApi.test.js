import { describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";

vi.mock("react-apexcharts", () => ({ default: () => null }));

import {
  getContractedApiMethods,
  isContractedApiPath,
} from "src/api/contracts/api-surface";
import {
  ACTION,
  BUILT_ACTIONS,
  COMPARE_AFTER_MS,
  FIRST_POLLS,
  FIRST_POLL_MS,
  LANES,
  POLL_MS,
  SYSTEM_MEASURES,
  TOPIC_REPORT_MEASURES,
  actionWorse,
  canMarkExpected,
  causeRows,
  compareGroups,
  changeIsWorse,
  changeDayWindows,
  chipName,
  dailyOnset,
  confidenceLine,
  countWords,
  dayRange,
  deltaChip,
  deltaTip,
  evalMeasures,
  familyWord,
  formatValue,
  forwardedState,
  groupSides,
  groupSources,
  groupsRequest,
  checkedFooter,
  headlineOf,
  heldRange,
  howChecks,
  isAllTopicsMetric,
  isCurrentMeasure,
  isFinalError,
  isScopedRequest,
  laneLabelFor,
  leadEventId,
  markExpected,
  measureRequest,
  metricLabel,
  mixModel,
  mixShares,
  oddsTiles,
  pollInterval,
  previousDaysRequest,
  previousDaysWindows,
  primaryAction,
  revertEvalOffer,
  questionOf,
  restorePromptAction,
  rolloutFor,
  rolloutOf,
  rolloutText,
  saveExplanation,
  setDefaultPromptVersion,
  shortQuestionOf,
  shouldRetry,
  shownChecks,
  shownConfidence,
  snapshotNotes,
  stripSources,
  templateIdOf,
  topicExplanationRequest,
  topicMeasureName,
  topicMeasureOptions,
  unsaveExplanation,
  verdictCause,
  verdictSentence,
  waterfallModel,
  guardNextVersion,
  guardOffer,
  guardSaved,
} from "../whyApi";
import { forkChartModel, tooltipWhen } from "../ForkChart";
import {
  ALL_STATES_SOURCES,
  ALSO_MOVED,
  MODEL_EVENT,
  PROMPT_EVENT,
  PROMPT_WATERFALL,
  RELEASE_COMPARE,
  comparedExplanation,
  costOverlapExplanation,
  explanation,
  rampDay,
} from "./whyFixtures";

// The basic explanation with its prompt cause ramped up on the spans, as
// the server needs to split runs by it.
const rampedExplanation = (overrides = {}) => {
  const base = explanation();
  return explanation({
    ...overrides,
    result: {
      events: base.result.events.map((event) =>
        event.id === PROMPT_EVENT
          ? { ...event, ramp: rampDay("2026-11-25", 0.6) }
          : event,
      ),
      ...(overrides.result ?? {}),
    },
  });
};

describe("Guard next version", () => {
  it("is offered for a whole-project answer led by a ramped prompt", () => {
    expect(guardOffer(rampedExplanation())).toEqual({
      label: "Guard next version",
      tip: "Saves the runs that failed with Prompt v2.4 as a dataset and a Simulate scenario",
      lead: "Prompt v2.4",
    });
  });

  it("is not offered where the server saves no runs", () => {
    // No ramp: the runs cannot be split by the version.
    const base = explanation();
    const unramped = explanation({
      result: {
        events: base.result.events.map((event) =>
          event.id === PROMPT_EVENT ? { ...event, ramp: null } : event,
        ),
      },
    });
    expect(guardOffer(unramped)).toBeNull();
    // Inside filters, or one topic.
    const ramped = rampedExplanation();
    const filtered = rampedExplanation({
      request: {
        ...ramped.request,
        scope: { filters: [{ key: "service_name", op: "eq", value: "x" }] },
      },
    });
    expect(guardOffer(filtered)).toBeNull();
    // A saved report's sample, or a topic answer inside filters.
    const report = rampedExplanation({
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "resolution_rate", run_id: "r1" },
      },
    });
    expect(guardOffer(report)).toBeNull();
    const topicFiltered = rampedExplanation({
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "resolution_rate" },
        scope: { filters: [{ key: "service_name", op: "eq", value: "x" }] },
      },
    });
    expect(guardOffer(topicFiltered)).toBeNull();
    // Not finished, or led by no prompt or model.
    expect(guardOffer({ ...base, status: "running" })).toBeNull();
    expect(
      guardOffer(
        rampedExplanation({ result: { cause_event_id: null, waterfall: [] } }),
      ),
    ).toBeNull();
    const toolLeads = rampedExplanation({
      result: {
        events: [{ id: "tool:x", kind: "tool", ref: "x", ramp: [{}] }],
        cause_event_id: "tool:x",
      },
    });
    expect(guardOffer(toolLeads)).toBeNull();
  });

  it("is offered on a topic's answer led by a change its sessions record", () => {
    // The topic's sessions keep the version they ran, ramp or not; the
    // drop left pairs that went worse to save.
    const base = explanation();
    const topicRequest = {
      ...base.request,
      metric: {
        type: "topic_measure",
        id: "resolution_rate",
        higher_is_better: true,
      },
      scope: { topic_id: "t1" },
    };
    const pairsWorse = {
      summary: { flips: { worse: 12, better: 3, same: 5 } },
    };
    const unramped = explanation({
      request: topicRequest,
      result: {
        behaviour: pairsWorse,
        events: base.result.events.map((event) =>
          event.id === PROMPT_EVENT ? { ...event, ramp: null } : event,
        ),
      },
    });
    expect(guardOffer(unramped)?.lead).toBe("Prompt v2.4");
    // A named release, as its marker names it.
    const release = explanation({
      request: topicRequest,
      result: {
        behaviour: pairsWorse,
        events: [
          {
            id: "agent:1",
            kind: "agent",
            ref: "m1",
            label: "Agent 1.9",
            origin: "from release markers",
          },
        ],
        cause_event_id: "agent:1",
      },
    });
    expect(guardOffer(release)?.lead).toBe("Agent 1.9");
    // A note marked by hand is not a release the sessions keep.
    const note = explanation({
      request: topicRequest,
      result: {
        behaviour: pairsWorse,
        events: [
          {
            id: "agent:2",
            kind: "agent",
            ref: "m2",
            label: "Deploy",
            origin: "from marked changes",
          },
        ],
        cause_event_id: "agent:2",
      },
    });
    expect(guardOffer(note)).toBeNull();
  });

  it("is not offered on a topic's change that left no failing session", () => {
    const base = explanation();
    const topicRequest = {
      ...base.request,
      metric: {
        type: "topic_measure",
        id: "resolution_rate",
        higher_is_better: true,
      },
    };
    // No pair went worse.
    const noneWorse = explanation({
      request: topicRequest,
      result: { behaviour: { summary: { flips: { worse: 0, same: 20 } } } },
    });
    expect(guardOffer(noneWorse)).toBeNull();
    // A change for the better, whatever its pairs.
    const better = explanation({
      request: topicRequest,
      result: {
        behaviour: { summary: { flips: { worse: 2, better: 30 } } },
        change: {
          ...base.result.change,
          onset: { ...base.result.change.onset, delta: 31 },
        },
      },
    });
    expect(guardOffer(better)).toBeNull();
  });

  it("posts the explanation to the guard route", async () => {
    const post = vi.spyOn(axios, "post").mockResolvedValue({
      data: { status: true, result: { saved: 3 } },
    });
    try {
      await expect(guardNextVersion("e1")).resolves.toEqual({ saved: 3 });
      expect(post).toHaveBeenCalledWith("/tracer/why/actions/guard/", {
        explanation_id: "e1",
      });
      expect(getContractedApiMethods("/tracer/why/actions/guard/")).toEqual([
        "post",
      ]);
    } finally {
      post.mockRestore();
    }
  });

  it("says what was saved, and opens Simulate or the dataset", () => {
    expect(
      guardSaved({
        saved: 12,
        existing: false,
        simulate_url: "/dashboard/simulate/scenarios/s1",
        dataset_url: "/dashboard/develop/d1?tab=data",
      }),
    ).toEqual({
      message:
        "Saved 12 failing conversations as a dataset and a Simulate scenario. The next version is tested on them before release.",
      link: {
        label: "Open in Simulate",
        to: "/dashboard/simulate/scenarios/s1",
      },
    });
    // No agent in the project: no scenario, the dataset opens instead.
    expect(
      guardSaved({
        saved: 1,
        existing: true,
        simulate_url: null,
        dataset_url: "/dashboard/develop/d1?tab=data",
      }),
    ).toEqual({
      message: "Already saved: 1 failing conversation is in a dataset.",
      link: { label: "Open dataset", to: "/dashboard/develop/d1?tab=data" },
    });
    // A new dataset with no scenario fills its rows after the answer.
    expect(
      guardSaved({
        saved: 200,
        existing: false,
        simulate_url: null,
        dataset_url: "/dashboard/develop/d1?tab=data",
      }).message,
    ).toBe(
      "Saving 200 failing conversations as a dataset; its rows fill in over a few minutes. The next version is tested on them before release.",
    );
  });
});

describe("the API contract", () => {
  // The page reads through apiPath(), which refuses a path the generated
  // contract does not list. This fails until the backend change that adds
  // the read has regenerated the contract on this branch's base.
  it("lists the explanation read the page makes", () => {
    expect(
      isContractedApiPath("/tracer/why/explanations/{explanation_id}/"),
    ).toBe(true);
  });

  it("lists the release and comparison requests, with their methods", () => {
    expect(getContractedApiMethods("/tracer/why/markers/")).toEqual(
      expect.arrayContaining(["get", "post"]),
    );
    expect(getContractedApiMethods("/tracer/why/explanations/")).toEqual(
      expect.arrayContaining(["post"]),
    );
  });

  it("lists the prompt version read the Open prompt link makes", () => {
    expect(
      getContractedApiMethods(
        "/model-hub/prompt-history-executions/execution-details/{execution_id}/",
      ),
    ).toEqual(expect.arrayContaining(["get"]));
  });

  it("lists the metrics catalog read the Measure menu makes for evals", () => {
    expect(getContractedApiMethods("/tracer/dashboard/metrics/")).toEqual(
      expect.arrayContaining(["get"]),
    );
  });

  // The real mark, with only the HTTP call answered here. Like the contract
  // case below, it fails until the backend's mark endpoint has regenerated
  // the contract on this branch.
  it("posts the mark to the explanation's own route and returns its marker", async () => {
    const post = vi.spyOn(axios, "post").mockResolvedValue({
      data: { status: true, result: { id: "m1", kind: "expected" } },
    });
    try {
      await expect(markExpected("e1")).resolves.toEqual({
        id: "m1",
        kind: "expected",
      });
      expect(post).toHaveBeenCalledTimes(1);
      expect(post).toHaveBeenCalledWith(
        "/tracer/why/explanations/e1/expected/",
      );
    } finally {
      post.mockRestore();
    }
  });

  it("lists marking an explanation's change as expected", () => {
    expect(
      getContractedApiMethods(
        "/tracer/why/explanations/{explanation_id}/expected/",
      ),
    ).toEqual(expect.arrayContaining(["post"]));
  });

  it("lists saving an explanation to the project's changes, both ways", () => {
    expect(
      getContractedApiMethods(
        "/tracer/why/explanations/{explanation_id}/saved/",
      ),
    ).toEqual(expect.arrayContaining(["post", "delete"]));
  });

  it("lists Prompts' Set as default, which Restore calls", () => {
    expect(
      getContractedApiMethods("/model-hub/prompt-templates/{id}/set_default/"),
    ).toEqual(expect.arrayContaining(["post"]));
  });

  it("saves and unsaves through the explanation's own route", async () => {
    const post = vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { id: "e1", saved_at: "2026-12-02T00:00:00+00:00" } },
    });
    const remove = vi.spyOn(axios, "delete").mockResolvedValue({
      data: { result: { id: "e1", saved_at: null } },
    });
    try {
      await expect(saveExplanation("e1")).resolves.toEqual({
        id: "e1",
        saved_at: "2026-12-02T00:00:00+00:00",
      });
      expect(post).toHaveBeenCalledWith("/tracer/why/explanations/e1/saved/");
      await expect(unsaveExplanation("e1")).resolves.toEqual({
        id: "e1",
        saved_at: null,
      });
      expect(remove).toHaveBeenCalledWith("/tracer/why/explanations/e1/saved/");
    } finally {
      post.mockRestore();
      remove.mockRestore();
    }
  });

  it("makes a version the default by its id", async () => {
    const post = vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { id: "v23", is_default: true } },
    });
    try {
      await setDefaultPromptVersion("t1", "v23");
      expect(post).toHaveBeenCalledWith(
        "/model-hub/prompt-templates/t1/set_default/",
        { version_id: "v23" },
      );
    } finally {
      post.mockRestore();
    }
  });
});

describe("canMarkExpected", () => {
  const base = explanation().result;

  it("offers the mark for good news and for a change in the eval itself", () => {
    expect(canMarkExpected(base, false)).toBe(true);
    expect(canMarkExpected({ ...base, family: "measurement" }, true)).toBe(
      true,
    );
    expect(canMarkExpected({ ...base, family: "measurement" }, null)).toBe(
      true,
    );
  });

  it("does not offer it for a change for the worse, or one with no side", () => {
    expect(canMarkExpected(base, true)).toBe(false);
    expect(canMarkExpected(base, null)).toBe(false);
  });

  it("needs the snapshot to name the change with a label and a time", () => {
    const good = (result) => canMarkExpected({ ...base, ...result }, false);
    expect(good({ cause_event_id: null, waterfall: [] })).toBe(false);
    expect(good({ cause_event_id: "prompt:gone" })).toBe(false);
    const events = (patch) =>
      base.events.map((e) => (e.id === PROMPT_EVENT ? { ...e, ...patch } : e));
    expect(good({ events: events({ label: " " }) })).toBe(false);
    // Nothing printable, as the server reads the name.
    const unprintable = String.fromCodePoint(0x200b, 0x2028, 0x07);
    expect(good({ events: events({ label: unprintable }) })).toBe(false);
    const named = `${String.fromCodePoint(0x200b)}v4`;
    expect(good({ events: events({ label: named }) })).toBe(true);
    expect(good({ events: events({ at: "yesterday" }) })).toBe(false);
    // Without a cause, the largest measured part is the change.
    expect(
      good({
        cause_event_id: null,
        waterfall: [{ kind: "step", event_id: PROMPT_EVENT }],
      }),
    ).toBe(true);
    expect(canMarkExpected(null, false)).toBe(false);
  });
});

describe("chipName", () => {
  it.each([
    ["kb", "not_connected", "KB (Knowledge base), Not connected"],
    ["traffic", "no_change", "Traffic (Kinds of requests), No change"],
    ["prompt", "cause", "Prompts, Cause"],
    ["gateway", "not_tested", "Gateway, Not checked"],
  ])("names %s in state %s %j", (lane, state, name) => {
    expect(chipName(lane, state)).toBe(name);
  });
});

// The server's plan for the fixture's prompt cause, v2.4 of Support.
const RESTORE_PLAN = {
  template_id: "9a0b1c2d-0000-4000-8000-000000000007",
  template_name: "Support",
  cause: {
    id: "3f1c9a52-0000-4000-8000-000000000024",
    version: "v2.4",
    is_default: true,
  },
  restore: {
    id: "9a8b7c6d-0000-4000-8000-000000000023",
    version: "v2.3",
    is_default: false,
  },
};

describe("primaryAction", () => {
  const resultWith = (over = {}) => explanation({ result: over }).result;
  const every = Object.values(ACTION);
  const noCause = (kind, over = {}) =>
    resultWith({ verdict: { kind }, cause_event_id: null, ...over });

  // The snapshot does not name the version before the cause, so the link
  // names none and does not claim to restore one.
  it("opens the cause's prompt for a prompt cause, with the level without it", () => {
    expect(primaryAction(resultWith(), { worse: true })).toEqual({
      id: ACTION.OPEN_PROMPT,
      label: "Open prompt",
      tip: "Opens the prompt in Prompts · without this change: 91%",
      versionId: "3f1c9a52-0000-4000-8000-000000000024",
    });
    expect(primaryAction(resultWith(), { worse: true }).label).not.toMatch(
      /restore/i,
    );
  });

  it("reads the template a version belongs to, when Prompts names one", () => {
    expect(templateIdOf({ original_template: "t1" })).toBe("t1");
    expect(templateIdOf({ original_template: "" })).toBeNull();
    expect(templateIdOf(null)).toBeNull();
  });

  it("leaves the level out when the cause was not compared", () => {
    expect(
      primaryAction(resultWith({ comparisons: {} }), { worse: true })?.tip,
    ).toBe("Opens the prompt in Prompts");
  });

  it("offers it for a falling pass rate, never for a falling score that may be better low", () => {
    const pick = (output) =>
      primaryAction(resultWith(), {
        worse: actionWorse(
          { metric: { type: "eval_metric", id: "c1", output } },
          -31,
        ),
      })?.id ?? null;
    // As the server saves it, and as older requests spell it.
    expect(pick("PASS_FAIL")).toBe(ACTION.OPEN_PROMPT);
    expect(pick("Pass/Fail")).toBe(ACTION.OPEN_PROMPT);
    // A score's better side is not in the snapshot.
    expect(pick("SCORE")).toBeNull();
    expect(pick(undefined)).toBeNull();
  });

  it("offers nothing for a falling pass rate whose verdict is reversed", () => {
    const metric = { type: "eval_metric", id: "c1", output: "PASS_FAIL" };
    const reversed = { metric: { ...metric, reverse_output: true } };
    expect(actionWorse(reversed, -31)).toBeNull();
    expect(actionWorse(reversed, 31)).toBeNull();
    expect(
      primaryAction(resultWith(), { worse: actionWorse(reversed, -31) }),
    ).toBeNull();
    // Saved only when set: without it the pass rate keeps its worse side.
    expect(actionWorse({ metric }, -31)).toBe(true);
  });

  it("keeps the known worse side of a system metric for the action", () => {
    const error = { metric: { type: "system_metric", id: "error_rate" } };
    expect(actionWorse(error, 3)).toBe(true);
    expect(actionWorse(error, -3)).toBe(false);
    expect(
      actionWorse({ metric: { type: "system_metric", id: "span_count" } }, 3),
    ).toBeNull();
    expect(actionWorse(null, null)).toBeNull();
  });

  it("offers no prompt when the change has no worse side", () => {
    expect(primaryAction(resultWith(), { worse: null })).toBeNull();
    expect(primaryAction(resultWith(), { worse: null, built: every })).toBe(
      null,
    );
  });

  it("offers nothing that Prompts does not know, or that is not a prompt", () => {
    const base = resultWith();
    const unknown = resultWith({
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, ref: "" } : event,
      ),
    });
    expect(primaryAction(unknown, { worse: true })).toBeNull();
    expect(
      primaryAction(resultWith({ cause_event_id: MODEL_EVENT }), {
        worse: true,
      }),
    ).toBeNull();
  });

  it.each(["overlap", "timing", "unknown"])(
    "never makes recording a release the primary when the verdict is %s",
    (kind) => {
      // As in the design, "Add a release marker" stays in the ⋯ menu.
      const result = resultWith({
        family: null,
        verdict: { kind, headline: "x" },
        cause_event_id: null,
      });
      expect(primaryAction(result)).toBeNull();
    },
  );

  it("has no action for normal ups and downs, or without a verdict", () => {
    const noise = resultWith({
      family: "noise",
      verdict: { kind: "noise", headline: "Not a real change" },
      cause_event_id: null,
    });
    expect(primaryAction(noise)).toBeNull();
    expect(primaryAction(null)).toBeNull();
    expect(primaryAction(resultWith({ verdict: null }))).toBeNull();
  });

  it("keeps the actions not built yet in their place, hidden", () => {
    const cases = [
      [resultWith({ family: "measurement" }), {}, ACTION.MARK_EXPECTED],
      [noCause("timing", { family: "measurement" }), {}, ACTION.MARK_EXPECTED],
      [resultWith(), { worse: false }, ACTION.MARK_EXPECTED],
      [
        resultWith({ family: "noise", verdict: { kind: "noise" } }),
        {},
        ACTION.ALERT,
      ],
      [noCause("overlap"), {}, ACTION.REPLAY],
      [noCause("partial"), {}, ACTION.REPLAY],
    ];
    for (const [result, options, id] of cases) {
      expect(primaryAction(result, options)?.id === id).toBe(false);
      expect(primaryAction(result, { ...options, built: every })?.id).toBe(id);
    }
    expect(BUILT_ACTIONS).toEqual([
      ACTION.OPEN_PROMPT,
      ACTION.RESTORE_PROMPT,
      ACTION.ADD_MARKER,
      ACTION.OPEN_TOPIC,
    ]);
  });

  it("opens the new kind of request's topic when the users changed", () => {
    const cancel = {
      id: "traffic:t9:20261125T0000",
      kind: "traffic",
      at: "2026-11-25T00:00:00+00:00",
      label: "Cancel subscription",
      ramp: null,
      origin: "from Topics",
      ref: "t9",
      diff: {
        topic_id: "t9",
        lens: "want",
        name: "Cancel subscription",
        new: true,
      },
    };
    const users = resultWith({
      family: "users",
      events: [cancel],
      cause_event_id: cancel.id,
    });
    expect(primaryAction(users, { worse: true })).toEqual({
      id: ACTION.OPEN_TOPIC,
      label: "Open Cancel subscription",
      tip: "Opens the topic in Topics, where its fix plan is",
      topic: { lens: "want", topicId: "t9" },
    });
    // A users change that names no topic offers nothing to open.
    expect(primaryAction(resultWith({ family: "users" }))).toBeNull();
  });

  // As the server words it: a new kind of request is never compared, so
  // with nothing measured it stays a lead "not checked" and the verdict
  // fits by timing, with no family.
  it("opens a new kind of request that only fits by timing", () => {
    const cancel = {
      id: "traffic:t9:20261125T0000",
      kind: "traffic",
      at: "2026-11-25T00:00:00+00:00",
      label: "Cancel subscription",
      ramp: null,
      origin: "from Topics",
      ref: "t9",
      diff: { topic_id: "t9", lens: "want", name: "Cancel subscription" },
    };
    const row = (state, eventId) => ({
      source: "traffic",
      origin: "from Topics",
      event_id: eventId,
      state,
      word: "Cancel subscription, Nov 25, not checked",
    });
    const timing = (sources) =>
      noCause("timing", { family: null, events: [cancel], sources });
    expect(
      primaryAction(timing([row("not_tested", cancel.id)]), { worse: true }),
    ).toMatchObject({
      id: ACTION.OPEN_TOPIC,
      label: "Open Cancel subscription",
      topic: { lens: "want", topicId: "t9" },
    });
    expect(
      primaryAction(timing([row("not_tested", cancel.id)]), { worse: false }),
    ).toMatchObject({ id: ACTION.OPEN_TOPIC });
    // Ruled out, or a row that names no change, opens nothing.
    expect(primaryAction(timing([row("not_it", cancel.id)]))).toBeNull();
    expect(primaryAction(timing([row("not_tested", null)]))).toBeNull();
    // A topic's own explanation (or one inside filters) never opens
    // another topic as its one button.
    const fits = timing([row("not_tested", cancel.id)]);
    expect(primaryAction(fits, { worse: true, scoped: true })).toBeNull();
    // With another change fitting by timing too, opening one would pick a
    // cause the run did not find: no single action.
    const two = timing([
      row("not_tested", cancel.id),
      {
        source: "prompt",
        origin: "from Prompts",
        event_id: "prompt:v23:20261124T0000",
        state: "not_tested",
        word: "v2.3, Nov 24, not checked",
      },
    ]);
    expect(primaryAction(two, { worse: true })).toBeNull();
  });

  it("reads a topic or filtered request as scoped", () => {
    expect(
      isScopedRequest({
        metric: { type: "topic_measure", id: "resolution_rate" },
      }),
    ).toBe(true);
    expect(isScopedRequest({ scope: { filters: [{ column_id: "x" }] } })).toBe(
      true,
    );
    expect(isScopedRequest({ scope: { filter_count: 1 } })).toBe(true);
    expect(
      isScopedRequest({
        metric: { type: "system_metric", id: "error_rate" },
        scope: {},
      }),
    ).toBe(false);
  });

  it("offers the replay, once built, for changes that landed together, whichever way it moved and whatever led", () => {
    for (const family of [null, "agent", "measurement", "users"]) {
      const overlap = noCause("overlap", { family });
      expect(primaryAction(overlap, { worse: false })).toBeNull();
      expect(primaryAction(overlap, { worse: false, built: every })?.id).toBe(
        ACTION.REPLAY,
      );
    }
  });

  it("has no primary for a change for the better with no cause", () => {
    expect(primaryAction(noCause("unknown"), { worse: false })).toBeNull();
  });

  it("keeps every label within three words", () => {
    const labels = [
      primaryAction(resultWith(), { worse: true }),
      primaryAction(resultWith(), { worse: true, restore: RESTORE_PLAN }),
      // Recording a release is never the primary; a replay, once built, is.
      primaryAction(
        resultWith({ verdict: { kind: "unknown" }, cause_event_id: null }),
        { built: every },
      ),
    ].map((action) => action.label);
    for (const label of labels) {
      expect(countWords(label)).toBeLessThanOrEqual(3);
    }
  });
});

describe("Restore", () => {
  const result = explanation().result;

  it("restores the version before a prompt cause when the plan names one", () => {
    expect(
      primaryAction(result, { worse: true, restore: RESTORE_PLAN }),
    ).toEqual({
      id: ACTION.RESTORE_PROMPT,
      label: "Restore v2.3",
      // Where it should land: the level sessions without the change held.
      tip: "Restore v2.3 · back near 91% · Makes v2.3 the default in Prompts",
      plan: RESTORE_PLAN,
      done: false,
    });
  });

  it("opens the prompt without a plan, as for those who cannot change Prompts", () => {
    for (const restore of [null, undefined, {}]) {
      expect(primaryAction(result, { worse: true, restore })?.id).toBe(
        ACTION.OPEN_PROMPT,
      );
    }
  });

  it("is done once the earlier version is the default again", () => {
    const restored = {
      ...RESTORE_PLAN,
      cause: { ...RESTORE_PLAN.cause, is_default: false },
      restore: { ...RESTORE_PLAN.restore, is_default: true },
    };
    expect(restorePromptAction(result, restored)).toMatchObject({
      label: "Restore v2.3",
      done: true,
    });
  });

  it("needs the plan to be for the cause the snapshot names", () => {
    const withCause = (id) => ({
      ...RESTORE_PLAN,
      cause: { ...RESTORE_PLAN.cause, id },
    });
    const other = withCause("00000000-0000-4000-8000-000000000099");
    expect(restorePromptAction(result, other)).toBeNull();
    expect(primaryAction(result, { worse: true, restore: other })?.id).toBe(
      ACTION.OPEN_PROMPT,
    );
    // The same id in other letters is the same version.
    const upper = withCause(RESTORE_PLAN.cause.id.toUpperCase());
    expect(restorePromptAction(result, upper)?.id).toBe(ACTION.RESTORE_PROMPT);
  });

  it("is never offered for a change for the better, or a model cause", () => {
    expect(
      primaryAction(result, { worse: false, restore: RESTORE_PLAN })?.id,
    ).not.toBe(ACTION.RESTORE_PROMPT);
    const model = explanation({ result: { cause_event_id: MODEL_EVENT } });
    expect(restorePromptAction(model.result, RESTORE_PLAN)).toBeNull();
  });
});

describe("A topic's explanation asked again", () => {
  const TOPIC = {
    type: "topic_measure",
    id: "resolution_rate",
    topic_id: "11111111-0000-4000-8000-000000000001",
    lens: "want",
    name: "Refund status",
    measure_label: "Resolution rate",
  };
  const topicExplanation = ({ metric = {}, scope = {}, ...rest } = {}) => {
    const base = explanation();
    const asked = { ...TOPIC, ...metric };
    return explanation({
      metric: asked,
      request: {
        ...base.request,
        metric: asked,
        window: { ...base.request.window, bucket: "day" },
        scope: {
          topic_id: asked.topic_id,
          lens: asked.lens,
          name: asked.name,
          ...scope,
        },
      },
      ...rest,
    });
  };

  it("asks the same topic about another measure over the same days", () => {
    expect(
      topicExplanationRequest(topicExplanation(), {
        measureId: "escalation_rate",
      }),
    ).toEqual({
      project_id: "p1",
      metric: {
        type: "topic_measure",
        id: "escalation_rate",
        topic_id: TOPIC.topic_id,
        lens: "want",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "day",
    });
  });

  it("keeps the two stretches of days a topic's page set against each other", () => {
    // Yesterday against the same day last week; a month against the last.
    const day = {
      start: "2026-12-11T00:00:00+00:00",
      before_end: "2026-12-12T00:00:00+00:00",
      split_at: "2026-12-18T00:00:00+00:00",
      end: "2026-12-19T00:00:00+00:00",
      bucket: "hour",
    };
    const month = {
      start: "2026-10-20T00:00:00+00:00",
      split_at: "2026-11-19T00:00:00+00:00",
      end: "2026-12-19T00:00:00+00:00",
      bucket: "day",
    };
    for (const asked of [day, month]) {
      const { start, end, bucket, ...days } = asked;
      const saved = topicExplanation();
      Object.assign(saved.request, days, { window: { start, end, bucket } });
      for (const other of [
        { measureId: "escalation_rate" },
        { topicId: "a" },
        { allTopics: true },
      ]) {
        const body = topicExplanationRequest(saved, other);
        expect(body).toMatchObject(asked);
        expect("before_end" in body).toBe("before_end" in asked);
      }
      // "When it started", or around a release: a question of its own.
      for (const other of [{ auto: true }, { markerId: "m1" }]) {
        const body = topicExplanationRequest(saved, other);
        expect(body).not.toHaveProperty("split_at");
        expect(body).not.toHaveProperty("before_end");
      }
    }
  });

  it("asks the same measure of another topic, and keeps a report's run", () => {
    const body = topicExplanationRequest(
      topicExplanation({ metric: { run_id: "r1" } }),
      { topicId: "a" },
    );
    expect(body.metric).toEqual({
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "a",
      lens: "want",
      run_id: "r1",
    });
    expect(body).not.toHaveProperty("filters_from");
  });

  it("copies a filtered topic's filters on the server, never sending them", () => {
    const saved = topicExplanation({ scope: { filter_count: 2 } });
    const body = topicExplanationRequest(saved, { measureId: "ended_badly" });
    expect(body.filters_from).toBe("e1");
    expect(body).not.toHaveProperty("topic_filters");
    expect(
      topicExplanationRequest(topicExplanation(), { measureId: "x" }),
    ).not.toHaveProperty("filters_from");
  });

  it("compares a topic around a release, with one side's length", () => {
    const body = topicExplanationRequest(topicExplanation(), {
      markerId: "m1",
    });
    expect(body).toMatchObject({ compare: "before_marker", marker_id: "m1" });
    const compared = topicExplanation();
    compared.request.compare = RELEASE_COMPARE;
    expect(topicExplanationRequest(compared, { markerId: "m1" })).toEqual({
      project_id: "p1",
      metric: {
        type: "topic_measure",
        id: "resolution_rate",
        topic_id: TOPIC.topic_id,
        lens: "want",
      },
      start: RELEASE_COMPARE.before.start,
      end: RELEASE_COMPARE.before.end,
      bucket: "day",
      compare: "before_marker",
      marker_id: "m1",
    });
    // Another measure keeps the release the comparison was read around.
    expect(
      topicExplanationRequest(compared, { measureId: "escalation_rate" }),
    ).toMatchObject({ compare: "before_marker", marker_id: "m1" });
    // "When it started" asks the saved window again, found in the series.
    const auto = topicExplanationRequest(compared, { auto: true });
    expect(auto).not.toHaveProperty("compare");
    expect(auto).not.toHaveProperty("marker_id");
    expect(auto.start).toBe(compared.request.window.start);
  });

  it("asks the same measure over every topic of the lens (All topics)", () => {
    const body = topicExplanationRequest(
      topicExplanation({ metric: { run_id: "r1" } }),
      { allTopics: true },
    );
    // A lens and no topic, read live: no topic and no report's run.
    expect(body.metric).toEqual({
      type: "topic_measure",
      id: "resolution_rate",
      lens: "want",
    });
    const every = topicExplanation({
      metric: { topic_id: undefined, name: "All topics" },
    });
    expect(isAllTopicsMetric(every.request.metric)).toBe(true);
    expect(isAllTopicsMetric(topicExplanation().request.metric)).toBe(false);
    // Asked again with another measure, it stays over every topic.
    expect(
      topicExplanationRequest(every, { measureId: "escalation_rate" }).metric,
    ).toEqual({ type: "topic_measure", id: "escalation_rate", lens: "want" });
    // It is named by its measure: "Why did Resolution rate drop?".
    expect(metricLabel(every)).toBe("Resolution rate");
  });
});

describe("A lens's measures", () => {
  const CATALOG = {
    default: "resolution_rate",
    caption: "Explain another number",
    groups: [
      {
        id: "builtin",
        label: "Measures",
        items: [
          { id: "resolution_rate", label: "Task completed" },
          { id: "escalation_rate", label: "Return rate" },
          { id: "signal_reasked", label: "Re-asked" },
          { id: "thumbs_down_rate", label: "Thumbs-down rate" },
        ],
      },
      {
        id: "evals",
        // The server's catalog word; the explainer's menu says "Evals".
        label: "Your evals",
        items: [{ id: "eval:c1", label: "Eval · Tone" }],
      },
      {
        id: "attributes",
        label: "Attributes",
        items: [{ id: "attr:plan_tier", label: "Plan tier" }],
      },
    ],
  };

  it("lists what a topic can be explained on, in the project's words", () => {
    expect(topicMeasureOptions(CATALOG)).toEqual([
      {
        id: "resolution_rate",
        label: "Task completed",
        group: "Measures",
        groupId: "builtin",
      },
      {
        id: "escalation_rate",
        label: "Return rate",
        group: "Measures",
        groupId: "builtin",
      },
      {
        id: "signal_reasked",
        label: "Re-asked",
        group: "Measures",
        groupId: "builtin",
      },
      { id: "eval:c1", label: "Eval · Tone", group: "Evals", groupId: "evals" },
    ]);
  });

  it("keeps only a report's own readings for a report sample", () => {
    expect(
      topicMeasureOptions(CATALOG, { report: true }).map((item) => item.id),
    ).toEqual(["resolution_rate", "escalation_rate"]);
    expect(TOPIC_REPORT_MEASURES).toContain("resolution_rate");
    expect(TOPIC_REPORT_MEASURES).not.toContain("thumbs_down_rate");
  });

  it("lists nothing from a catalog it cannot read", () => {
    expect(topicMeasureOptions(null)).toEqual([]);
    expect(topicMeasureOptions({ groups: [{ items: [null, {}] }] })).toEqual(
      [],
    );
  });
});

describe("forwardedState", () => {
  it("passes on where the page was opened from, and the new subject", () => {
    const filters = [{ key: "attr:language", op: "eq", value: "Spanish" }];
    expect(
      forwardedState(
        { from: "observe-graph", sourceProjectId: "p1", filters, other: 1 },
        { topic: false, name: "Error rate", lens: null },
      ),
    ).toEqual({
      from: "observe-graph",
      sourceProjectId: "p1",
      filters,
      subject: { topic: false, name: "Error rate", lens: null },
    });
    expect(forwardedState(null)).toEqual({});
    expect(forwardedState({ from: "ask" }, { name: "" })).toEqual({
      from: "ask",
    });
  });
});

describe("isFinalError", () => {
  it.each([400, 401, 402, 403, 404])("treats %s as final", (status) => {
    expect(isFinalError(status)).toBe(true);
  });

  it.each([500, 502, undefined])("lets %s be retried", (status) => {
    expect(isFinalError(status)).toBe(false);
  });
});

describe("the read's polling and retries", () => {
  const query = (status, runStatus) => ({
    state: { status, data: runStatus ? { status: runStatus } : undefined },
  });

  it.each(["pending", "running"])("polls a %s run", (runStatus) => {
    expect(pollInterval(query("success", runStatus))).toBe(POLL_MS);
  });

  it("reads a fresh run sooner at first, then every POLL_MS", () => {
    const read = (count) => ({
      state: {
        status: "success",
        data: { status: "running" },
        dataUpdateCount: count,
      },
    });
    expect(pollInterval(read(1))).toBe(FIRST_POLL_MS);
    expect(pollInterval(read(FIRST_POLLS))).toBe(FIRST_POLL_MS);
    expect(pollInterval(read(FIRST_POLLS + 1))).toBe(POLL_MS);
    expect(FIRST_POLL_MS).toBeLessThan(POLL_MS);
  });

  it.each(["completed", "failed", undefined])(
    "stops polling a run that is %s",
    (runStatus) => {
      expect(pollInterval(query("success", runStatus))).toBe(false);
    },
  );

  it("stops polling once the read has failed, even mid-run", () => {
    expect(pollInterval(query("error", "running"))).toBe(false);
    expect(pollInterval(undefined)).toBe(false);
  });

  it.each([400, 401, 402, 403, 404])("does not retry a %s", (statusCode) => {
    expect(shouldRetry(0, { statusCode })).toBe(false);
    expect(shouldRetry(0, { response: { status: statusCode } })).toBe(false);
  });

  it("retries a server fault or no answer twice", () => {
    expect(shouldRetry(0, { statusCode: 500 })).toBe(true);
    expect(shouldRetry(1, new Error("network"))).toBe(true);
    expect(shouldRetry(2, { statusCode: 500 })).toBe(false);
  });
});

describe("stripSources", () => {
  it.each([
    ["no snapshot", null],
    ["no sources", {}],
    ["sources that are not a list", { sources: "prompt" }],
  ])("reads every lane as not connected with %s", (_label, result) => {
    const sources = stripSources(result);
    expect(sources.map((s) => s.lane)).toEqual(LANES);
    expect(new Set(sources.map((s) => s.state))).toEqual(
      new Set(["not_connected"]),
    );
  });

  it("orders by state, then by lane", () => {
    const sources = stripSources({ sources: ALL_STATES_SOURCES });
    expect(sources.map((s) => `${s.state}:${s.lane}`)).toEqual([
      "cause:model",
      "partly:prompt",
      "not_it:tool",
      "after:eval",
      "not_tested:kb",
      "no_change:gateway",
      "no_change:traffic",
      "not_connected:agent",
    ]);
    expect(
      groupSources(sources).map((g) => [g.label, g.sources.length]),
    ).toEqual([
      ["Cause", 1],
      ["Part cause", 1],
      ["Not it", 1],
      ["Came after", 1],
      ["Not checked", 1],
      [null, 2],
      // Each not-connected chip says "Connect" itself.
      [null, 1],
    ]);
  });

  it("never reads an unconnected lane as no change", () => {
    const sources = stripSources({
      sources: [{ source: "kb", state: "no_change", word: "No change" }],
      lanes: [{ source: "kb", state: "not_connected", origin: "" }],
    });
    expect(sources.find((s) => s.lane === "kb").state).toBe("not_connected");
  });

  it("keeps the first row of a lane named twice and ignores unknown lanes", () => {
    const sources = stripSources({
      sources: [
        { source: "prompt", state: "cause", word: "first" },
        { source: "prompt", state: "not_it", word: "second" },
        { source: "release", state: "cause", word: "old lane name" },
        null,
      ],
    });
    expect(sources).toHaveLength(8);
    expect(sources[0]).toMatchObject({ lane: "prompt", word: "first" });
  });
});

describe("shownConfidence", () => {
  const connected = stripSources({
    sources: LANES.map((source) => ({ source, state: "no_change" })),
  });

  it.each([
    ["very_likely", connected, "very_likely"],
    ["very_likely", undefined, "likely"],
    ["likely", connected, "likely"],
    ["timing_only", undefined, "timing_only"],
    ["cant_separate", undefined, "cant_separate"],
    [null, connected, null],
    ["sure", connected, null],
  ])("shows %s as %s (with these lanes)", (confidence, sources, shown) => {
    const result = { confidence, sources: sources ? undefined : [] };
    expect(shownConfidence(result, sources ?? stripSources(result))).toBe(
      shown,
    );
  });

  it("holds the cap the server names, even with every lane in the strip", () => {
    expect(
      shownConfidence(
        { confidence: "very_likely", confidence_capped_by: ["kb"] },
        connected,
      ),
    ).toBe("likely");
  });
});

describe("confidenceLine", () => {
  const connected = stripSources({
    sources: LANES.map((source) => ({ source, state: "no_change" })),
  });

  it("says why a verdict is held at Likely", () => {
    const { result } = explanation();
    expect(confidenceLine(result)).toBe("Likely · 6 sources not connected");
  });

  it("counts a lane the server names but the strip shows read as not read", () => {
    const result = { confidence: "likely", confidence_capped_by: ["kb"] };
    expect(confidenceLine(result, connected)).toBe(
      "Likely · 1 source not read",
    );
    const both = stripSources({
      sources: LANES.map((source) => ({
        source,
        state: source === "agent" ? "not_connected" : "no_change",
      })),
    });
    expect(
      confidenceLine(
        { confidence: "likely", confidence_capped_by: ["agent", "kb"] },
        both,
      ),
    ).toBe("Likely · 2 sources: 1 not connected, 1 not read");
  });

  it.each([
    ["very_likely", "Very likely"],
    ["likely", "Likely"],
    ["timing_only", "Only timing so far"],
    ["cant_separate", "Can't separate yet"],
    [null, null],
  ])("is just the word for %s with every lane checked", (confidence, line) => {
    expect(confidenceLine({ confidence }, connected)).toBe(line);
  });
});

describe("shownChecks", () => {
  it("leaves out the checks that did not run", () => {
    const { result } = explanation();
    expect(shownChecks(result).map((check) => check.id)).toEqual([
      "timing",
      "same_days",
    ]);
    expect(
      shownChecks({
        checks: [
          { id: "a", label: "A", state: "not_applicable", text: "x" },
          { id: "b", label: "B", state: "fail", text: "y" },
          null,
          { id: "c", state: "pass" },
        ],
      }).map((check) => check.id),
    ).toEqual(["b"]);
    expect(shownChecks({ checks: "timing" })).toEqual([]);
  });
});

describe("revertEvalOffer", () => {
  const evalCause = (diff, family = "measurement") => ({
    family,
    cause_event_id: "eval:c1:v4",
    events: [{ id: "eval:c1:v4", kind: "eval", label: "Tone v4", diff }],
  });
  const DIFF = { config_id: "c1", old_version_id: "v3", new_version_id: "v4" };

  it("names the eval whose scoring can go back", () => {
    expect(revertEvalOffer(evalCause(DIFF))).toEqual({
      name: "Tone",
      label: "Tone v4",
      action: "Revert eval",
    });
    // The change names the version it goes back to: the menu says it.
    expect(revertEvalOffer(evalCause({ ...DIFF, old_version: 3 })).action).toBe(
      "Revert to v3",
    );
  });

  it("offers nothing without the version before, or for another change", () => {
    expect(
      revertEvalOffer(evalCause({ ...DIFF, old_version_id: null })),
    ).toBeNull();
    expect(revertEvalOffer(evalCause(DIFF, "agent"))).toBeNull();
    expect(revertEvalOffer(explanation().result)).toBeNull();
    expect(revertEvalOffer(null)).toBeNull();
  });
});

describe("howChecks", () => {
  it("names each check for the ⓘ, with a pass, a fail or not run", () => {
    expect(howChecks(explanation().result)).toEqual([
      {
        id: "timing",
        label: "Timing fits",
        state: "pass",
        text: "Prompt v2.4 landed just before it moved.",
      },
      {
        id: "same_days",
        label: "Same-day check",
        state: "pass",
        text: "With it 55 vs without 91, same days.",
      },
    ]);
    expect(
      howChecks({
        verdict: { kind: "eval_changed" },
        checks: [
          {
            id: "same_days",
            label: "Re-scored old sessions",
            state: "not_run",
          },
        ],
      }),
    ).toEqual([
      {
        id: "same_days",
        label: "Re-scored old sessions",
        state: "not_run",
        text: "",
      },
    ]);
  });

  // The design's row for normal ups and downs: whether the number left its
  // normal range. It used to be dropped with the timing row it stands in.
  it("lists the normal-range check for normal ups and downs, and no timing row", () => {
    expect(
      howChecks({
        verdict: { kind: "noise" },
        checks: [
          {
            id: "timing",
            label: "Outside the normal range",
            state: "fail",
            text: "It stays within its normal range.",
          },
          { id: "same_days", label: "Same days", state: "not_applicable" },
        ],
      }),
    ).toEqual([
      {
        id: "timing",
        // Named by where the number is, as the design's checkLabel does:
        // "Outside the normal range" beside "It stays within" contradicted
        // itself.
        label: "Inside normal range",
        state: "fail",
        text: "It stays within its normal range.",
      },
    ]);
    expect(
      howChecks({
        verdict: { kind: "noise" },
        checks: [{ id: "timing", label: "Timing fits", state: "fail" }],
      }),
    ).toEqual([]);
  });

  it("writes the normal-range row's range as the tile does, never below zero for a cost or a count", () => {
    const noiseOn = (unit, lo, hi, text) =>
      howChecks({
        verdict: { kind: "noise" },
        series: { unit },
        change: { is_noise: true, normal_band: { lo, hi } },
        checks: [
          {
            id: "timing",
            label: "Outside the normal range",
            state: "fail",
            text,
          },
        ],
      })[0].text;
    // The server's sentence prints the raw band, its low end below zero.
    expect(
      noiseOn(
        "USD",
        -20.34,
        22.69,
        "It stays within its normal range, -20.34 to 22.69.",
      ),
    ).toBe("It stays within its normal range, $0–$22.69.");
    expect(
      noiseOn(
        "spans",
        -4667.8,
        5207,
        "The last point is outside its normal range, -4,668 to 5,207, but no lasting change stands out.",
      ),
    ).toBe(
      "The last point is outside its normal range, 0–5,207, but no lasting change stands out.",
    );
    expect(
      noiseOn("%", 85, 87, "It stays within its normal range, 85 to 87."),
    ).toBe("It stays within its normal range, 85%–87%.");
    // As the engine's own number writer prints it: no commas.
    expect(
      noiseOn("spans", -4667.8, 5207, "Its normal range, -4668 to 5207."),
    ).toBe("Its normal range, 0–5,207.");
  });

  it("checks a new kind of request by new against same requests", () => {
    const rows = howChecks({
      verdict: { kind: "mix" },
      series: { unit: "%" },
      decompose: { mix: { new_part: -2.5, same_part: -1.9, delta: -4.4 } },
      checks: [
        {
          id: "timing",
          label: "Timing fits",
          state: "pass",
          text: "Cancel subscription started Nov 26.",
        },
        {
          id: "same_days",
          label: "Same days, side by side",
          state: "fail",
          text: "No clear comparison yet.",
        },
      ],
    });
    expect(rows.map((row) => [row.label, row.state, row.text])).toEqual([
      ["Timing fits", "pass", "Cancel subscription started Nov 26."],
      [
        "New vs same requests",
        "pass",
        "New topics −2.5, the same topics −1.9.",
      ],
    ]);
  });
});

describe("checkedFooter", () => {
  it("counts the lanes read, the changes in the window and those near the start", () => {
    // The window runs Nov 18 – Dec 1, but the chart draws its points, Nov
    // 23 to Nov 26: the four days the chart shows.
    expect(checkedFooter(explanation())).toMatch(
      /^\d+ sources? checked · 2 changes in 4 days · 1 near when it started\.$/,
    );
    const whole = explanation({
      result: {
        series: {
          unit: "%",
          points: [
            { t: "2026-11-18T00:00:00+00:00" },
            { t: "2026-12-01T23:00:00+00:00" },
          ],
        },
      },
    });
    expect(checkedFooter(whole)).toMatch(/· 2 changes in 14 days · /);
    // With no point drawn, the window's days.
    const empty = explanation({
      result: { series: { unit: "%", points: [] } },
    });
    expect(checkedFooter(empty)).toMatch(/· 2 changes in 14 days/);
  });

  it("leaves out the start for normal ups and downs, and says nothing without lanes", () => {
    const base = explanation();
    const noise = {
      ...base,
      result: {
        ...base.result,
        verdict: { kind: "noise", headline: "Not a real change" },
        change: { ...base.result.change, is_noise: true },
      },
    };
    expect(checkedFooter(noise)).toMatch(/· 2 changes in 4 days\.$/);
    expect(checkedFooter({ result: {} })).toBe("");
  });
});

describe("snapshotNotes", () => {
  it("says when the numbers are from and when the change recovered", () => {
    expect(
      snapshotNotes(
        explanation({
          truth_status: "recovered",
          recovered_at: "2026-12-03T05:00:00+00:00",
        }),
      ).map((note) => note.text),
    ).toEqual(["Numbers as of Dec 2, 00:00 UTC", "Recovered on Dec 3"]);
  });

  it("says nothing it does not know", () => {
    expect(snapshotNotes(explanation()).map((note) => note.key)).toEqual([
      "snapshot",
    ]);
    expect(
      snapshotNotes({ truth_status: "recovered", recovered_at: null }),
    ).toEqual([expect.objectContaining({ text: "Recovered" })]);
    expect(snapshotNotes(null)).toEqual([]);
  });
});

describe("leadEventId", () => {
  it("is the cause, else the first measured part", () => {
    expect(leadEventId({ cause_event_id: "a" })).toBe("a");
    expect(
      leadEventId({
        cause_event_id: null,
        waterfall: [
          { kind: "anchor", label: "Before", value: 1 },
          { kind: "step", event_id: "b", d: -1 },
        ],
      }),
    ).toBe("b");
    expect(leadEventId({ waterfall: null })).toBeNull();
  });
});

describe("numbers and words", () => {
  it.each([
    [61, "%", "61%"],
    [4.25, "%", "4.3%"],
    [1240, "ms", "1,240 ms"],
    [0.0421, "USD", "$0.042"],
    [12, "spans", "12"],
    [null, "%", "–"],
    [Number.NaN, "%", "–"],
  ])("formats %s %s as %s", (value, unit, text) => {
    expect(formatValue(value, unit)).toBe(text);
  });

  it("counts words the way the budget does", () => {
    expect(countWords("< 1 in 10,000")).toBe(3);
    expect(countWords("±2.4 points · likely range")).toBe(4);
    expect(countWords("")).toBe(0);
  });

  it("knows which way is worse", () => {
    expect(changeIsWorse({ metric: { type: "eval_metric" } }, -3)).toBe(true);
    expect(
      changeIsWorse(
        { metric: { type: "system_metric", id: "error_rate" } },
        -3,
      ),
    ).toBe(false);
    expect(
      changeIsWorse({ metric: { type: "system_metric", id: "span_count" } }, 3),
    ).toBeNull();
    expect(changeIsWorse(null, null)).toBeNull();
  });

  it("asks the question the snapshot can answer", () => {
    expect(questionOf(explanation())).toBe(
      "Why did Task completion drop from 92% to 61%?",
    );
    expect(
      questionOf(
        explanation({ result: { change: { onset: null, is_noise: true } } }),
      ),
    ).toBe("Did Task completion change?");
    expect(questionOf({ request: { label: "cost" }, result: {} })).toBe(
      "Why did cost change?",
    );
    expect(questionOf(null)).toBe("Why did this number change?");
  });

  it("says what a cost or a count is per", () => {
    // The series adds up each bucket, so its levels are amounts per bucket.
    const total = (id, label, bucket) => ({
      request: {
        metric: { type: "system_metric", id },
        label,
        window: { bucket },
      },
      result: {
        series: { unit: id === "cost" ? "USD" : "" },
        change: {
          onset: { t: "2026-12-09T19:00:00Z", delta: 0.055 },
          segments: [{ mean: 0.013 }, { mean: 0.068 }],
        },
      },
    });
    expect(questionOf(total("cost", "cost", "hour"))).toMatch(
      /^Why did cost per hour rise from \$0\.013 to \$0\.068\?$/,
    );
    expect(metricLabel(total("cost", "cost", "day"))).toBe("cost per day");
    expect(metricLabel(total("span_count", "span count", "hour"))).toBe(
      "span count per hour",
    );
    expect(metricLabel(total("cost", "cost"))).toBe("cost");
    // A rate of the same bucket is no amount per hour.
    expect(metricLabel(total("error_rate", "error rate", "hour"))).toBe(
      "error rate",
    );
  });

  it("names a hand-off's explanation by its question without the levels", () => {
    expect(shortQuestionOf(explanation())).toBe(
      "Why did Task completion drop?",
    );
    expect(
      shortQuestionOf(
        explanation({ result: { change: { onset: null, is_noise: true } } }),
      ),
    ).toBe("Did Task completion change?");
    expect(shortQuestionOf(null)).toBe("Why did this number change?");
  });

  it("says the slowest 1 in 20 where the saved label says p95", () => {
    const slow = {
      request: {
        metric: { type: "system_metric", id: "latency_p95" },
        label: "p95 latency",
      },
      result: {},
    };
    expect(metricLabel(slow)).toBe("latency (slowest 1 in 20)");
    expect(questionOf(slow)).toBe("Why did latency (slowest 1 in 20) change?");
    expect(
      metricLabel({
        request: { metric: { type: "system_metric", id: "error_rate" } },
        label: "error rate",
      }),
    ).toBe("error rate");
    expect(metricLabel(null)).toBe("");
  });

  it("names the typical latency without p50", () => {
    const typical = {
      request: {
        metric: { type: "system_metric", id: "latency_p50" },
        label: "p50 latency",
      },
      result: {},
    };
    expect(metricLabel(typical)).toBe("latency (typical)");
  });

  // A topic's measure as the server saves it: the measure's name in the
  // metric, and the topic and the measure in the label.
  const topicExplanation = (measure, measureLabel) => {
    const base = explanation();
    const metric = {
      type: "topic_measure",
      id: measure,
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
      measure_label: measureLabel,
    };
    const label = `Refund status · ${measureLabel}`;
    return explanation({
      metric,
      label,
      request: { ...base.request, metric, label },
    });
  };

  it("names a topic's own measure by its topic, as Topics does", () => {
    const resolution = topicExplanation("resolution_rate", "Resolution rate");
    expect(metricLabel(resolution)).toBe("Refund status");
    expect(questionOf(resolution)).toBe(
      "Why did Refund status drop from 92% to 61%?",
    );
    expect(shortQuestionOf(resolution)).toBe("Why did Refund status drop?");
    // A list row with no request.
    const { request, result, ...row } = resolution;
    expect(request && result).toBeTruthy();
    expect(shortQuestionOf(row)).toBe("Why did Refund status change?");
    // A topic with no name keeps the saved label.
    const unnamed = topicExplanation("resolution_rate", "Resolution rate");
    delete unnamed.request.metric.name;
    expect(metricLabel(unnamed)).toBe("Refund status · Resolution rate");
  });

  it("keeps the measure in the name of a topic's other measures", () => {
    const latency = topicExplanation("latency_p95", "Latency p95");
    expect(metricLabel(latency)).toBe("Refund status · Latency p95");
    expect(shortQuestionOf(latency)).toBe(
      "Why did Refund status · Latency p95 drop?",
    );
    // Two measures of one topic read apart, in the list as well.
    const escalation = topicExplanation("escalation_rate", "Escalation rate");
    const { request, result, ...row } = escalation;
    expect(request && result).toBeTruthy();
    expect(metricLabel(row)).toBe("Refund status · Escalation rate");
    expect(metricLabel(row)).not.toBe(metricLabel(latency));
    // With no saved label, the topic and the measure the metric names.
    delete escalation.label;
    delete escalation.request.label;
    expect(metricLabel(escalation)).toBe("Refund status · Escalation rate");
    delete escalation.request.metric.measure_label;
    expect(metricLabel(escalation)).toBe("Refund status");
  });

  it("names a topic's measure by itself", () => {
    const { request } = topicExplanation("escalation_rate", "Escalation rate");
    expect(topicMeasureName(request)).toBe("Escalation rate");
    // The topic's own measure, from a request that does not name it.
    const own = topicExplanation("resolution_rate", "Resolution rate").request;
    delete own.metric.measure_label;
    expect(topicMeasureName(own)).toBe("Resolution rate");
    delete request.metric.measure_label;
    expect(topicMeasureName(request)).toBe("");
    expect(topicMeasureName(explanation().request)).toBe("");
    expect(topicMeasureName(null)).toBe("");
  });

  it("names a topic's number in a model change's table by its measure", () => {
    const { comparisons } = explanation().result;
    const { result } = explanation({
      result: {
        comparisons: {
          ...comparisons,
          [MODEL_EVENT]: {
            ...comparisons[MODEL_EVENT],
            also_moved: ALSO_MOVED,
          },
        },
        cause_event_id: MODEL_EVENT,
        waterfall: [
          { kind: "anchor", label: "Before", value: 92 },
          {
            kind: "step",
            label: "claude-haiku-5-5",
            d: -30,
            event_id: MODEL_EVENT,
            source: "model",
          },
          { kind: "rest", label: "Not explained", d: -1, leads: null },
          { kind: "anchor", label: "After", value: 61 },
        ],
      },
    });
    const explained = (request, label) => {
      const [row] = causeRows(result, undefined, request, label);
      return row.modelTable.rows.map((measure) => measure.label);
    };
    const escalation = topicExplanation("escalation_rate", "Escalation rate");
    expect(explained(escalation.request, "Refund status")).toEqual([
      "Escalation rate",
      "Error rate",
      "Cost per trace",
    ]);
    const own = topicExplanation("resolution_rate", "Resolution rate");
    expect(explained(own.request, "Refund status")[0]).toBe("Resolution rate");
    // Any other number keeps the name it is given.
    expect(explained(explanation().request, "task completion")[0]).toBe(
      "Task completion",
    );
  });

  it("asks with the levels in the metric's unit", () => {
    const slower = explanation({
      request: {
        metric: { type: "system_metric", id: "latency_p95" },
        label: "p95 latency",
        window: {},
      },
      result: {
        series: { unit: "ms", points: [] },
        change: {
          onset: { t: "2026-11-24T22:00:00+00:00", delta: 400 },
          segments: [{ mean: 900 }],
          is_noise: false,
        },
      },
    });
    expect(questionOf(slower)).toBe(
      "Why did latency (slowest 1 in 20) rise from 900 ms to 1,300 ms?",
    );
  });
});

describe("the change's windows", () => {
  const at = (iso) => Date.parse(iso);

  it("writes a day range with both days included", () => {
    expect(
      dayRange(at("2026-11-18T00:00:00Z"), at("2026-12-01T23:00:00Z")),
    ).toBe("Nov 18–Dec 1");
    // Within one month the month is said once.
    expect(
      dayRange(at("2026-11-18T00:00:00Z"), at("2026-11-24T22:00:00Z")),
    ).toBe("Nov 18–24");
    expect(
      dayRange(at("2026-11-24T01:00:00Z"), at("2026-11-24T22:00:00Z")),
    ).toBe("Nov 24");
    expect(dayRange(null, at("2026-11-24T22:00:00Z"))).toBe("");
    expect(
      dayRange(at("2026-11-25T00:00:00Z"), at("2026-11-24T00:00:00Z")),
    ).toBe("");
  });

  it("reads the days before and after from the two sides the levels come from", () => {
    expect(changeDayWindows(explanation())).toEqual({
      before: "Nov 18–24",
      // From the first full day after the change. The window ends at Dec 2,
      // 00:00, exclusive: its last day is Dec 1.
      after: "Nov 25–Dec 1",
      from: "Nov 24, 22:00 UTC",
    });
  });

  it("keeps the change's own day when no full day follows it", () => {
    const base = explanation();
    const late = explanation({
      request: {
        ...base.request,
        window: { ...base.request.window, end: "2026-11-25T00:00:00+00:00" },
      },
      result: {
        change: {
          ...base.result.change,
          segments: [
            base.result.change.segments[0],
            {
              ...base.result.change.segments[1],
              end: "2026-11-24T23:00:00+00:00",
            },
          ],
        },
      },
    });
    expect(changeDayWindows(late).after).toBe("Nov 24");
  });

  it("starts the after days on a change at midnight itself", () => {
    const base = explanation();
    const midnight = explanation({
      result: {
        change: {
          ...base.result.change,
          segments: [
            base.result.change.segments[0],
            {
              ...base.result.change.segments[1],
              start: "2026-11-25T00:00:00+00:00",
            },
          ],
        },
      },
    });
    expect(changeDayWindows(midnight).after).toBe("Nov 25–Dec 1");
  });

  it("reads a comparison around a release from its two sides, from the release's day", () => {
    const saved = comparedExplanation();
    // The onset is the release itself; the first point after it is later.
    saved.result.change.onset = {
      ...saved.result.change.onset,
      t: RELEASE_COMPARE.at,
    };
    saved.result.change.segments = [
      {
        start: RELEASE_COMPARE.before.start,
        end: "2026-11-28T09:00:00+00:00",
        mean: 92,
      },
      {
        start: "2026-11-28T11:00:00+00:00",
        end: "2026-12-01T23:00:00+00:00",
        mean: 61,
      },
    ];
    expect(changeDayWindows(saved)).toEqual({
      before: "Nov 14–28",
      after: "Nov 28–Dec 1",
      from: "Nov 28, 10:00 UTC",
    });
  });

  it("says when it changed from the after side's start when the onset has no time", () => {
    const base = explanation();
    const untimed = explanation({
      result: {
        change: {
          ...base.result.change,
          onset: { ...base.result.change.onset, t: undefined },
          segments: [
            base.result.change.segments[0],
            {
              ...base.result.change.segments[1],
              start: "2026-11-24T23:00:00+00:00",
            },
          ],
        },
      },
    });
    expect(changeDayWindows(untimed).from).toBe("Nov 24, 23:00 UTC");
  });

  const noiseOnly = () =>
    explanation({
      result: {
        change: { ...explanation().result.change, is_noise: true },
      },
    });

  it("has no windows when nothing moved, or the sides have no times", () => {
    expect(changeDayWindows(noiseOnly())).toBeNull();
    expect(
      changeDayWindows(
        explanation({
          result: {
            change: {
              onset: { delta: -31 },
              segments: [{ mean: 92 }],
              is_noise: false,
            },
          },
        }),
      ),
    ).toBeNull();
    expect(changeDayWindows(null)).toBeNull();
  });

  // The fixture's change with its onset at `t` and its after side from
  // `start` (none given: the snapshot does not say).
  const dailyAt = (t, start, end) => {
    const base = explanation().result;
    const [beforeSide, afterSide] = base.change.segments;
    return {
      ...base,
      change: {
        ...base.change,
        onset: { ...base.change.onset, t },
        segments: [beforeSide, { ...afterSide, start, end }],
      },
    };
  };

  it("draws a daily chart's change on the day Compare names as the first after day", () => {
    // Daily points: the after side starts on a midnight, the run's own
    // split, whatever the onset's time.
    expect(
      dailyOnset(
        dailyAt("2026-11-24T22:00:00+00:00", "2026-11-25T00:00:00+00:00"),
      ),
    ).toBe(at("2026-11-25T00:00:00Z"));
    // A comparison around a release early on Nov 25 leaves that day out:
    // its after side, and the days Compare names after it, start Nov 26.
    const compared = comparedExplanation();
    compared.request.window.bucket = "day";
    compared.result = dailyAt(
      "2026-11-25T06:00:00+00:00",
      "2026-11-26T00:00:00+00:00",
      "2026-12-01T00:00:00+00:00",
    );
    expect(dailyOnset(compared.result)).toBe(at("2026-11-26T00:00:00Z"));
    expect(changeDayWindows(compared).after).toBe("Nov 26–Dec 1");
    // An after side that starts inside a day starts its days at the next
    // midnight, unless no point is left after it, as changeDayWindows has
    // them.
    expect(
      dailyOnset(
        dailyAt("2026-11-24T22:00:00+00:00", "2026-11-24T22:00:00+00:00"),
      ),
    ).toBe(at("2026-11-25T00:00:00Z"));
    expect(
      dailyOnset(
        dailyAt(
          "2026-11-24T22:00:00+00:00",
          "2026-11-24T22:00:00+00:00",
          "2026-11-24T23:00:00+00:00",
        ),
      ),
    ).toBe(at("2026-11-24T00:00:00Z"));
  });

  it("draws a daily chart's change on the midnight nearest it when the snapshot does not say where its after side starts", () => {
    expect(dailyOnset(dailyAt("2026-11-24T22:00:00+00:00"))).toBe(
      at("2026-11-25T00:00:00Z"),
    );
    // Early in a day: that day, mostly at the new level.
    expect(dailyOnset(dailyAt("2026-11-25T06:00:00+00:00"))).toBe(
      at("2026-11-25T00:00:00Z"),
    );
    expect(dailyOnset(dailyAt("2026-11-25T00:00:00+00:00"))).toBe(
      at("2026-11-25T00:00:00Z"),
    );
    // Nothing moved, or no time to draw.
    expect(dailyOnset(noiseOnly().result)).toBeNull();
    expect(dailyOnset(dailyAt(undefined))).toBeNull();
    expect(dailyOnset(null)).toBeNull();
  });

  it("puts the levels and both windows in the delta's hover text", () => {
    expect(deltaTip(explanation())).toBe(
      "92% → 61% · Before Nov 18–24 · After Nov 25–Dec 1",
    );
    expect(
      deltaTip(
        explanation({
          result: {
            change: {
              onset: { delta: -31 },
              segments: [{ mean: 92 }],
              is_noise: false,
            },
          },
        }),
      ),
    ).toBe("92% → 61%");
    expect(deltaTip(noiseOnly())).toBe("");
  });
});

describe("the headline", () => {
  const verdict = (kind, headline) => ({ verdict: { kind, headline } });

  it("reads a cause as the share of the change it explains, points aside", () => {
    expect(headlineOf(explanation().result)).toEqual({
      text: "Prompt v2.4 · explains 97%",
      points: "30.2 of 31 points",
    });
    expect(
      headlineOf(
        verdict("cause", "acme-lab/acme-dialog-plus · 30.0 of 32.9 points"),
      ),
    ).toEqual({
      text: "acme-lab/acme-dialog-plus · explains 91%",
      points: "30.0 of 32.9 points",
    });
  });

  it("reads part causes the same way, and never over 100%", () => {
    expect(
      headlineOf(verdict("partial", "Prompt v2.4 + Tone v4 · 12 of 31 points")),
    ).toEqual({
      text: "Prompt v2.4 + Tone v4 · explains 39%",
      points: "12 of 31 points",
    });
    expect(
      headlineOf(verdict("partial", "Prompt v2.4 · 33 of 31 points")).text,
    ).toBe("Prompt v2.4 · explains 100%");
  });

  it("names a new kind of request that moved every topic's number", () => {
    const mix = {
      family: "users",
      ...verdict("mix", "Cancel subscription · 2.5 of 4.4 points"),
    };
    expect(headlineOf(mix)).toEqual({
      text: "New request: Cancel subscription · explains 57%",
      points: "2.5 of 4.4 points",
    });
  });

  it("draws a split by kind of request per topic, its rest as Other topics", () => {
    const model = waterfallModel({
      cause_event_id: "traffic:t9",
      family: "users",
      verdict: { kind: "mix" },
      waterfall: [
        { kind: "anchor", label: "Before", value: 75.1 },
        {
          kind: "step",
          label: "Cancel subscription",
          d: -2.5,
          event_id: "traffic:t9",
          topic_id: "t9",
          new: true,
        },
        { kind: "step", label: "Refund status", d: -2.1, event_id: null },
        { kind: "rest", label: "Other topics", d: 0.2, leads: null },
        { kind: "anchor", label: "After", value: 70.7 },
      ],
    });
    const columns = model.columns.map((column) => [column.label, column.kind]);
    expect(columns).toEqual([
      ["Before", "anchor"],
      ["Cancel subscription", "step"],
      ["Refund status", "step"],
      ["Other topics", "rest"],
      ["After", "anchor"],
    ]);
    expect(model.columns[1].cause).toBe(true);
    expect(model.columns[2].cause).toBe(false);
  });

  it("words normal ups and downs as the design does, when the run read a range", () => {
    const band = { normal_band: { lo: 80, hi: 95, method: "before_change" } };
    const none = { normal_band: { lo: null, hi: null, method: "none" } };
    const noise = (headline, change) => ({
      ...verdict("noise", headline),
      change,
    });
    expect(headlineOf(noise("Not a real change", band))).toEqual({
      text: "Inside the normal range",
      points: null,
    });
    // With no range read, nothing says it is inside one.
    for (const change of [undefined, none]) {
      expect(headlineOf(noise("Not a real change", change)).text).toBe(
        "Not a real change",
      );
    }
    // A last point outside the range keeps the server's words.
    expect(headlineOf(noise("Not a lasting change", band)).text).toBe(
      "Not a lasting change",
    );
  });

  it("counts the changes that fit by timing when it is not sure yet", () => {
    const base = explanation().result;
    // No same-days comparison read any of them, so they fit by timing only.
    const unsure = (events, bucket = null, comparisons = {}) =>
      headlineOf(
        {
          ...base,
          events,
          comparisons,
          verdict: { kind: "unknown", headline: "Not sure yet" },
        },
        bucket,
      ).text;
    // The prompt landed ten minutes after the onset's hour began; the model
    // a day and a half later.
    expect(unsure(base.events)).toBe("Not sure yet · 1 change fits by timing");
    const early = { ...base.events[1], id: "m0", at: "2026-11-22T09:00:00Z" };
    expect(unsure([...base.events, early])).toBe(
      "Not sure yet · 2 changes fit by timing",
    );
    // Over three days before it started does not fit.
    const old = { ...early, id: "m1", at: "2026-11-21T21:00:00Z" };
    expect(unsure([old])).toBe("Not sure yet");
    // A daily run reads the onset's whole day.
    const sameDay = { ...early, id: "m2", at: "2026-11-24T23:30:00Z" };
    expect(unsure([sameDay])).toBe("Not sure yet");
    expect(unsure([sameDay], "day")).toBe(
      "Not sure yet · 1 change fits by timing",
    );
    // Two stretches of days have no start to fit: their levels count rows.
    const [was, now] = base.change.segments;
    const segments = [
      { ...was, n: 90 },
      { ...now, n: 80 },
    ];
    const change = { ...base.change, segments };
    const verdict = { kind: "timing", headline: "Not sure yet" };
    const across = { ...base, change, comparisons: {}, verdict };
    expect(headlineOf(across, "day").text).toBe("Not sure yet");
    // A change a same-days comparison read is not one that fits by timing
    // only.
    expect(unsure(base.events, null, base.comparisons)).toBe("Not sure yet");
  });

  it("names changes that landed together with the change they made together", () => {
    const cost = costOverlapExplanation({
      result: {
        waterfall: [
          { kind: "anchor", label: "Before", value: 0.05 },
          {
            kind: "joint",
            label: "Prompt coder-v16 + Long-run routing",
            d: 0.011,
          },
          { kind: "rest", label: "Not explained", d: 0 },
          { kind: "anchor", label: "After", value: 0.061 },
        ],
      },
    }).result;
    expect(headlineOf(cost)).toEqual({
      text: "Prompt coder-v16 + Long-run routing · +22% together",
      points: null,
    });
    // A rate moves in points.
    const rate = {
      ...explanation().result,
      verdict: { kind: "overlap", headline: "Can't separate yet: 2 changes" },
      waterfall: [{ kind: "joint", label: "Prompt v2.4 + gpt-5", d: -31 }],
    };
    expect(headlineOf(rate).text).toBe(
      "Prompt v2.4 + gpt-5 · −31 points together",
    );
  });

  it("starts a cause in the kinds of requests with New request", () => {
    expect(
      headlineOf({
        family: "users",
        verdict: {
          kind: "cause",
          headline: "Cancel subscription · 2.5 of 4.4 points",
        },
      }),
    ).toEqual({
      text: "New request: Cancel subscription · explains 57%",
      points: "2.5 of 4.4 points",
    });
  });

  it("keeps every other headline as the server wrote it", () => {
    for (const [kind, text] of [
      ["overlap", "Can't separate yet: 2 changes landed together"],
      ["unknown", "Not sure yet"],
      // Nothing to divide by.
      ["cause", "Prompt v2.4 · 0 of 0 points"],
      ["cause", "Prompt v2.4"],
    ]) {
      expect(headlineOf(verdict(kind, text))).toEqual({ text, points: null });
    }
    expect(headlineOf({ verdict: { kind: "cause", headline: " " } })).toEqual({
      text: "No verdict",
      points: null,
    });
    expect(headlineOf(null).text).toBe("No verdict");
  });

  it("keeps the headline within ten words", () => {
    expect(
      countWords(headlineOf(explanation().result).text),
    ).toBeLessThanOrEqual(10);
  });

  it("names a cause or part cause in the strip's words, for a card", () => {
    expect(verdictCause(explanation().result)).toEqual({
      role: "Cause",
      name: "Prompt v2.4",
    });
    const both = verdict("partial", "Prompt v2.4 + Tone v4 · 12 of 31 points");
    expect(verdictCause(both)).toEqual({
      role: "Part cause",
      name: "Prompt v2.4 + Tone v4",
    });
    // A headline without its points names the change that leads.
    const base = explanation().result;
    const bare = { ...base, verdict: { kind: "cause", headline: " " } };
    expect(verdictCause(bare)).toEqual({ role: "Cause", name: "Prompt v2.4" });
  });

  it("names a new kind of request as the headline does, for a card", () => {
    const mix = {
      family: "users",
      verdict: {
        kind: "cause",
        headline: "Cancel subscription · 2.5 of 4.4 points",
      },
    };
    expect(verdictCause(mix)).toEqual({
      role: "Cause",
      name: "New request: Cancel subscription",
    });
    // A headline that already says so is not said twice.
    const said = {
      ...mix,
      verdict: {
        kind: "cause",
        headline: "New request: Cancel subscription · 2.5 of 4.4 points",
      },
    };
    expect(verdictCause(said).name).toBe("New request: Cancel subscription");
    // A new kind of request that carried most of the number is its cause.
    const most = { ...mix, verdict: { ...mix.verdict, kind: "mix" } };
    expect(verdictCause(most).role).toBe("Cause");
    expect(verdictCause(most).name).toBe("New request: Cancel subscription");
  });

  it("names no cause for any other verdict, or with no name", () => {
    expect(verdictCause(verdict("noise", "Not a real change"))).toBeNull();
    expect(verdictCause(verdict("unknown", "Not sure yet"))).toBeNull();
    expect(verdictCause(verdict("cause", "Prompt v2.4"))).toBeNull();
    expect(verdictCause(null)).toBeNull();
  });

  it.each([
    ["agent", "Your agent changed"],
    ["users", "Your users changed"],
    ["measurement", "How it's measured changed"],
    ["noise", "Normal ups and downs"],
  ])("names the %s family in the eyebrow", (family, word) => {
    expect(familyWord({ family })).toBe(word);
    expect(countWords(word)).toBeLessThanOrEqual(4);
  });

  it("has no eyebrow without a family", () => {
    expect(familyWord({ family: null })).toBe("");
    expect(familyWord({ family: "something_new" })).toBe("");
    expect(familyWord(null)).toBe("");
  });
});

describe("another measure", () => {
  it("offers the system metrics the explanation API accepts, never named p50 or p95", () => {
    expect(SYSTEM_MEASURES.map((m) => m.id)).toEqual([
      "error_rate",
      "latency_p50",
      "latency_p95",
      "cost",
      "span_count",
    ]);
    for (const { label } of SYSTEM_MEASURES) {
      expect(label).not.toMatch(/\bp(50|95)\b/);
      expect(countWords(label)).toBeLessThanOrEqual(6);
    }
  });

  it("knows the measure a saved explanation is about", () => {
    const errors = { type: "system_metric", id: "error_rate" };
    expect(isCurrentMeasure(explanation(), errors)).toBe(false);
    expect(
      isCurrentMeasure(explanation(), {
        type: "eval_metric",
        id: "7D9F3C1E-0000-4000-8000-000000000001",
      }),
    ).toBe(true);
    expect(isCurrentMeasure(null, errors)).toBe(false);
  });

  it("asks the same windows about another measure", () => {
    expect(
      measureRequest(explanation(), { type: "system_metric", id: "cost" }),
    ).toEqual({
      project_id: "p1",
      metric: { type: "system_metric", id: "cost" },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
    });
  });

  it("asks around the same release for a saved comparison", () => {
    expect(
      measureRequest(comparedExplanation(), {
        type: "system_metric",
        id: "error_rate",
      }),
    ).toEqual({
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: RELEASE_COMPARE.before.start,
      end: RELEASE_COMPARE.before.end,
      bucket: "hour",
      compare: "before_marker",
      marker_id: "m1",
    });
  });

  it("keeps the evals with a single value, by their configured id", () => {
    expect(
      evalMeasures([
        {
          name: "c1",
          display_name: "Tone",
          category: "eval_metric",
          output_type: "PASS_FAIL",
        },
        {
          name: "c2",
          display_name: "Topic",
          category: "eval_metric",
          output_type: "CHOICES",
        },
        { name: "c3", category: "eval_metric", output_type: "SCORE" },
        { name: "latency", category: "system_metric" },
        null,
      ]),
    ).toEqual([
      { type: "eval_metric", id: "c1", label: "Tone" },
      { type: "eval_metric", id: "c3", label: "c3" },
    ]);
    expect(evalMeasures(undefined)).toEqual([]);
  });
});

describe("oddsTiles", () => {
  it("shows the chance of noise and the likely range", () => {
    expect(oddsTiles(explanation().result)).toEqual([
      expect.objectContaining({
        value: "< 1 in 10,000",
        label: "Chance of noise",
      }),
      expect.objectContaining({ value: "±2.4 points", label: "Likely range" }),
    ]);
  });

  it("shows the normal range when nothing moved", () => {
    const result = {
      series: { unit: "ms" },
      odds: { p: 0.4, bucket: "1 in 2", lo: 900, hi: 1300, inside: true },
    };
    expect(oddsTiles(result).map((t) => [t.value, t.label])).toEqual([
      ["1 in 2", "Chance of noise"],
      ["900 ms–1,300 ms", "Normal range"],
    ]);
  });

  it("names the method behind each tile", () => {
    const [pair, range] = oddsTiles(explanation().result);
    expect(pair.tooltip).toMatch(/^Pair test: /);
    expect(range.tooltip).toMatch(/^From both groups' 95% ranges/);
    const [wobble, normal] = oddsTiles({
      series: { unit: "ms" },
      change: { normal_band: { method: "same_weekday_4w" } },
      odds: { p: 0.4, bucket: "1 in 2", lo: 900, hi: 1300, inside: true },
    });
    expect(wobble.tooltip).toMatch(/^Day-to-day wobble: how far the last/);
    expect(normal.tooltip).toBe(
      "Day-to-day wobble: the same weekday and hour over the 4 weeks before, ± 2 standard deviations.",
    );
    // Changes that landed together: only the step's own p.
    const [step] = oddsTiles({
      verdict: { kind: "overlap" },
      odds: { p: 0.0004, bucket: "1 in 1,000" },
    });
    expect(step.tooltip).toMatch(/^Step test: /);
    // A pair whose ranges were dropped is still the pair test.
    const [bare] = oddsTiles({
      verdict: { kind: "cause" },
      odds: { p: 0.001, bucket: "1 in 1,000" },
    });
    expect(bare.tooltip).toMatch(/^Pair test: /);
  });

  // The server's range is a mean ± 2 standard deviations, with no limit.
  it.each([
    ["%", [0, 40], -42, 120, "0%–100%"],
    ["USD", [0.1, 0.9], -0.3, 1.5, "$0–$1.5"],
    // An eval's score can itself be below 0% or above 100%.
    ["%", [-20, 130], -90, 200, "−20% to 130%"],
    // The user sentiment runs from 1 to 5.
    ["score", [4.2, 4.8], 3.6, 5.4, "3.6–5"],
    ["score", [1, 1.4], 0.6, 1.8, "1–1.8"],
  ])("keeps a normal range in %s to values the number can have", (...row) => {
    const [unit, seen, lo, hi, shown] = row;
    const result = {
      series: { unit, points: seen.map((value) => ({ value })) },
      odds: { p: 0.4, bucket: "1 in 2", lo, hi, inside: true },
    };
    expect(oddsTiles(result)[1]).toMatchObject({
      value: shown,
      label: "Normal range",
    });
  });

  it.each([null, undefined, "1 in 20", {}])("shows nothing for %j", (odds) => {
    expect(oddsTiles({ odds })).toEqual([]);
  });

  it("never reads a normal range below zero, or a rate above 100", () => {
    const tile = (unit, lo, hi) =>
      oddsTiles({
        series: { unit },
        odds: { p: 0.44, bucket: "1 in 2", lo, hi, inside: true },
      })[1].value;
    // Saved before the server held the range to the unit.
    expect(tile("USD", -20.34, 22.69)).toBe("$0–$22.69");
    expect(tile("spans", -4667.8, 5207)).toBe("0–5,207");
    expect(tile("%", -3, 104)).toBe("0%–100%");
    // A unit that can go below zero keeps its range, written with "to" so
    // the minus never reads as part of a dash.
    expect(tile("", -3, 4)).toBe("−3 to 4");
    expect(tile("", 1, 4)).toBe("1–4");
  });
});

describe("Previous 7 days on a window that ends mid-day", () => {
  // Topics' windows end at the hour they were read, 11:00 here.
  const body = {
    project_id: "p1",
    metric: { type: "system_metric", id: "error_rate" },
    start: "2026-12-03T11:00:00.000Z",
    end: "2026-12-17T11:00:00.000Z",
    bucket: "day",
  };

  it("asks seven whole days against the seven before, no day on both", () => {
    expect(previousDaysRequest(body)).toEqual({
      ...body,
      start: "2026-12-03T00:00:00.000Z",
      end: "2026-12-17T00:00:00.000Z",
      split_at: "2026-12-10T00:00:00.000Z",
    });
    const asked = { request: { metric: body.metric, window: body } };
    expect(previousDaysWindows(asked)).toEqual({
      before: "Dec 3–9",
      after: "Dec 10–16",
    });
  });

  it("names only the days the series has points on", () => {
    // The series starts Dec 5 and ends Dec 15: the 7 + 7 days are read
    // where it has points, as the numbers are.
    const points = ["05", "08", "09", "10", "15"].map((day, i) => ({
      t: `2026-12-${day}T00:00:00+00:00`,
      value: i < 3 ? 90 : 60,
      n: 100,
    }));
    const asked = {
      request: { metric: body.metric, window: body },
      result: { series: { unit: "%", points } },
    };
    expect(previousDaysWindows(asked)).toEqual({
      before: "Dec 5–9",
      after: "Dec 10–15",
    });
  });

  it("keeps the window's end as sent when it is already whole", () => {
    const whole = { ...body, end: "2026-12-17T00:00:00+00:00" };
    expect(previousDaysRequest(whole).end).toBe("2026-12-17T00:00:00+00:00");
  });

  it("names the title's change chip in points for a rate", () => {
    expect(deltaChip(-31, "%")).toBe("↓31");
    expect(deltaChip(1.2, "%")).toBe("↑1.2");
    expect(deltaChip(880, "ms")).toBe("↑880 ms");
  });
});

describe("heldRange", () => {
  it("holds a range to what its unit can read", () => {
    expect(heldRange(-2, 5, "ms")).toEqual({ lo: 0, hi: 5 });
    expect(heldRange(90, 101, "%")).toEqual({ lo: 90, hi: 100 });
    expect(heldRange(-2, 5, "")).toEqual({ lo: -2, hi: 5 });
    expect(heldRange(null, 5, "%")).toEqual({ lo: null, hi: 5 });
  });

  it("writes a negative value with a true minus sign in every unit", () => {
    expect(formatValue(-4667.8, "spans")).toBe("−4,668");
    expect(formatValue(-20.34, "USD")).toBe("−$20.34");
    expect(formatValue(-5, "%")).toBe("−5%");
    expect(formatValue(-120, "ms")).toBe("−120 ms");
    // A value that rounds to zero takes no sign.
    expect(formatValue(-0.01, "%")).toBe("0%");
  });
});

describe("forkChartModel", () => {
  it("forks at the onset into the two groups' levels with their ranges", () => {
    const model = forkChartModel(explanation().result);
    const byRole = Object.fromEntries(model.series.map((s) => [s.role, s]));
    const onset = Date.parse("2026-11-24T22:00:00+00:00");
    expect(model.onset).toBe(onset);
    expect(byRole.with.data.map((p) => p.y)).toEqual([55, 55]);
    expect(byRole.with.data[0].x).toBe(onset);
    expect(byRole.without.data.map((p) => p.y)).toEqual([91, 91]);
    const [withLo, withHi] = byRole.withRange.data[0].y;
    const [withoutLo, withoutHi] = byRole.withoutRange.data[0].y;
    expect(withLo).toBeCloseTo(53.1);
    expect(withHi).toBeCloseTo(56.9);
    expect(withoutLo).toBeCloseTo(89.6);
    expect(withoutHi).toBeCloseTo(92.4);
    expect(model.rollout).toEqual({
      from: onset,
      to: Date.parse("2026-11-25T02:00:00+00:00"),
      share: 0.84,
    });
  });

  // The lead change with its own hourly ramp; the series runs to Nov 26.
  const withRamp = (shares) => {
    const base = explanation().result;
    const first = Date.parse("2026-11-24T22:00:00+00:00");
    const ramp = shares.map((share, i) => ({
      t: new Date(first + i * 3600 * 1000).toISOString(),
      share,
    }));
    return {
      ...base,
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, ramp } : event,
      ),
    };
  };
  const hour = (h) => Date.parse("2026-11-24T22:00:00+00:00") + h * 3600000;

  it("ends the rollout where it peaked for a change rolled back to 0", () => {
    const model = forkChartModel(withRamp([0.2, 0.5, 0.84, 0.84, 0, 0, 0]));
    expect(model.rollout).toEqual({ from: hour(0), to: hour(2), share: 0.84 });
  });

  it("keeps the label at the peak for a quiet last hour", () => {
    const model = forkChartModel(withRamp([0.2, 0.6, 0.84, 0.86, 0.31]));
    expect(model.rollout).toEqual({ from: hour(0), to: hour(2), share: 0.86 });
  });

  it("labels where the rollout settled, not its busiest hour", () => {
    // A day of hours around 87% with one hour at 91%: the readout's share
    // that day is 87%, and so is the label (it read "91% rolled out").
    const day = Array.from({ length: 24 }, (_, i) => (i === 5 ? 0.91 : 0.868));
    const until = hour(80);
    const ramp = [0.2, 0.5, ...day].map((share, i) => ({
      t: new Date(hour(i)).toISOString(),
      share,
    }));
    expect(rolloutOf(ramp, until).share).toBeCloseTo(0.8697, 3);
    expect(rolloutText(rolloutOf(ramp, until).share)).toBe("87% rolled out");
  });

  it("gives a change at its peak in its first hour that hour's width", () => {
    const model = forkChartModel(withRamp([0.9, 0.9, 0]));
    expect(model.rollout).toEqual({ from: hour(0), to: hour(1), share: 0.9 });
  });

  it("draws no rollout for a change that never reached a real share", () => {
    expect(forkChartModel(withRamp([0.01, 0, 0])).rollout).toBeNull();
    expect(forkChartModel(withRamp([0, 0])).rollout).toBeNull();
  });

  it("reads the rollout only over the compared days", () => {
    const until = hour(2);
    expect(
      rolloutOf(
        [
          { t: new Date(hour(0)).toISOString(), share: 0.3 },
          { t: new Date(hour(1)).toISOString(), share: 0.4 },
          { t: new Date(hour(5)).toISOString(), share: 0.95 },
        ],
        until,
      ),
    ).toEqual({ from: hour(0), to: hour(1), share: 0.4 });
    expect(rolloutOf(null, until)).toBeNull();
  });

  it("reads a peak inside a daily series' last bucket, but the chart labels only the share its points reach", () => {
    // The series is daily, its last point Nov 26 00:00; the change peaks at
    // 06:00 inside that last day, within the compared days.
    const result = withRamp([0.2, ...Array(31).fill(0.5), 0.95]);
    expect(hour(32)).toBe(Date.parse("2026-11-26T06:00:00+00:00"));
    // The band runs to the 95% hour, but the label says where the rollout
    // settled, Nov 25's 50% (its last full day), as the readout's day-by-day
    // share reads it: one busy hour is not the share the change reached.
    expect(rolloutFor(result, PROMPT_EVENT)).toEqual({
      from: hour(0),
      to: hour(32),
      share: 0.5,
    });
    expect(
      waterfallModel({ ...result, waterfall: PROMPT_WATERFALL }).columns[1],
    ).toMatchObject({ label: "Prompt v2.4", rollout: 0.5 });
    // The chart ends at Nov 26 00:00, six hours before the 95% hour: its
    // band is labelled with the 50% the change had reached by then.
    expect(forkChartModel(result).rollout).toEqual({
      from: hour(0),
      to: hour(1),
      share: 0.5,
    });
  });

  it("draws no band for a rollout that starts after the last point", () => {
    const base = explanation().result;
    const result = {
      ...base,
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT
          ? {
              ...event,
              ramp: [
                { t: "2026-11-26T02:00:00+00:00", share: 0.3 },
                { t: "2026-11-26T05:00:00+00:00", share: 0.9 },
              ],
            }
          : event,
      ),
    };
    expect(rolloutFor(result, PROMPT_EVENT)?.share).toBe(0.9);
    expect(forkChartModel(result).rollout).toBeNull();
  });

  it("reads the same rollout as the waterfall's cause", () => {
    const result = {
      ...explanation().result,
      waterfall: [
        { kind: "anchor", label: "Before", value: 92 },
        {
          kind: "step",
          label: "Prompt v2.4",
          d: -30.24,
          event_id: PROMPT_EVENT,
          source: "prompt",
        },
        { kind: "rest", label: "Not explained", d: -0.76, leads: null },
        { kind: "anchor", label: "After", value: 61 },
      ],
    };
    const chart = forkChartModel(result).rollout;
    expect(chart).toEqual(rolloutFor(result, PROMPT_EVENT));
    expect(waterfallModel(result).columns[1].rollout).toBe(chart.share);
  });

  it("ends the levels where the comparison ended, not at the series' end", () => {
    const onset = Date.parse("2026-11-24T22:00:00+00:00");
    const base = explanation().result;
    const model = forkChartModel({
      ...base,
      series: {
        ...base.series,
        points: [
          ...base.series.points,
          { t: "2026-12-10T00:00:00+00:00", value: 60 },
        ],
      },
    });
    const byRole = Object.fromEntries(model.series.map((s) => [s.role, s]));
    const end = onset + COMPARE_AFTER_MS;
    for (const role of ["with", "without", "withRange", "withoutRange"]) {
      expect(byRole[role].data.map((p) => p.x)).toEqual([onset, end]);
    }
    // The overall line still runs to the series' end.
    expect(byRole.overall.data.at(-1).x).toBe(
      Date.parse("2026-12-10T00:00:00+00:00"),
    );
  });

  it("names the chart's series with fixed words, the legend with the label", () => {
    const model = forkChartModel(explanation().result);
    expect(model.series.map((s) => s.name)).toEqual([
      "This change range",
      "Earlier versions range",
      "Overall",
      "This change",
      "Earlier versions",
    ]);
    expect(model.forkLines[0].name).toBe("Prompt v2.4");
  });

  it("draws only the line without a comparison for the lead", () => {
    const model = forkChartModel(
      explanation({ result: { comparisons: {} } }).result,
    );
    expect(model.series.map((s) => s.role)).toEqual(["overall"]);
    expect(model.rollout).toBeNull();
  });

  it("draws the normal range when nothing moved", () => {
    const model = forkChartModel(
      explanation({
        result: {
          change: {
            onset: null,
            segments: [],
            normal_band: { lo: 80, hi: 95, method: "same_weekday_4w" },
            is_noise: true,
          },
        },
      }).result,
    );
    expect(model.series.map((s) => s.role)).toEqual(["normal", "overall"]);
    // Read for the last point's weekday and hour, so it holds there.
    expect(model.band).toEqual({
      lo: 80,
      hi: 95,
      at: Date.parse("2026-11-26T00:00:00+00:00"),
    });
  });

  it("writes the tooltip's time in UTC, and nothing for a bad one", () => {
    expect(tooltipWhen(Date.parse("2026-11-24T22:00:00+00:00"))).toBe(
      "Nov 24, 22:00 UTC",
    );
    expect(tooltipWhen(Number.NaN)).toBe("");
    expect(tooltipWhen(8.64e15 + 1)).toBe("");
  });

  it("is null with no points to draw", () => {
    expect(forkChartModel(null)).toBeNull();
    expect(
      forkChartModel({ series: { points: [{ t: "not a time", value: 1 }] } }),
    ).toBeNull();
  });

  it("names the other side for the lane", () => {
    const model = forkChartModel(explanation().result);
    expect(model.forkLines.map((l) => l.name)).toEqual([
      "Prompt v2.4",
      "Earlier versions",
    ]);
  });

  it("forks on the largest measured part when there is no single cause", () => {
    const base = explanation().result;
    const model = forkChartModel({
      ...base,
      cause_event_id: null,
      waterfall: [{ kind: "step", event_id: PROMPT_EVENT, d: -20 }],
    });
    expect(model.forkLines.map((l) => l.value)).toEqual([55, 91]);
  });
});

describe("laneLabelFor", () => {
  it("names a voice project's model lane for its speech models too", () => {
    expect(laneLabelFor("model", true)).toBe("Models & speech");
    expect(laneLabelFor("model")).toBe("Model & provider");
    expect(laneLabelFor("prompt", true)).toBe("Prompts");
    expect(laneLabelFor("nope")).toBe("");
  });
});

describe("verdictSentence", () => {
  const noise = (unit, lo, hi, sentence) =>
    explanation({
      result: {
        series: { unit, points: [] },
        verdict: { kind: "noise", headline: "Not a real change", sentence },
        change: {
          onset: null,
          segments: [],
          normal_band: { lo, hi, method: "same_weekday_4w" },
          is_noise: true,
        },
      },
    });

  it("ends a saved noise sentence on the range the unit can read", () => {
    const cost = noise(
      "USD",
      -20.34,
      22.69,
      "Cost on Dec 1 is inside its normal range for a Sunday, -$20.34 to $22.69.",
    );
    expect(verdictSentence(cost)).toBe(
      "Cost on Dec 1 is inside its normal range for a Sunday, $0–$22.69.",
    );
    const count = noise(
      "count",
      -4668,
      5207,
      "Span count on Dec 1 is inside its normal range, -4,668 to 5,207.",
    );
    expect(verdictSentence(count)).toBe(
      "Span count on Dec 1 is inside its normal range, 0–5,207.",
    );
  });

  it("shows an Ask answer read over too few rows as the server says it", () => {
    // The run kept its points and their band, but read too few rows to call
    // the share inside it.
    const few = {
      verdict: {
        kind: "noise",
        headline: "Too few readings yet",
        sentence: "Only 9 answered rows fall in this window.",
      },
      change: {
        onset: null,
        segments: [],
        normal_band: { lo: 76, hi: 100, method: "before_change" },
        is_noise: true,
      },
      odds: null,
    };
    expect(headlineOf(few).text).toBe("Too few readings yet");
    expect(oddsTiles(few)).toEqual([]);
  });

  it("keeps a range the unit can already read as the server wrote it", () => {
    const rate = noise(
      "%",
      3.1,
      4.2,
      "Error rate on Dec 1 is inside its normal range, 3.1% to 4.2%.",
    );
    expect(verdictSentence(rate)).toBe(
      "Error rate on Dec 1 is inside its normal range, 3.1% to 4.2%.",
    );
  });
});

describe("A group comparison", () => {
  // Spanish sessions against English ones, same days. The engine keeps the
  // request as `compare: { mode: "groups" }` with the split's key and its
  // two values (it replaced the earlier sketch of a group against "the
  // rest" by prompt or model, which no request ever held).
  const SPLIT = { key: "attr:language", a: "Spanish", b: "English" };
  const grouped = (split = SPLIT, metric = null) => {
    const base = explanation();
    return {
      ...base,
      request: {
        ...base.request,
        ...(metric ? { metric } : {}),
        compare: { mode: "groups" },
        split,
      },
    };
  };

  it("names its two groups and the attribute they differ by", () => {
    expect(compareGroups(grouped())).toEqual({
      a: "Spanish",
      b: "English",
      key: "attr:language",
    });
    expect(compareGroups(explanation())).toBeNull();
    expect(compareGroups(grouped({ key: "attr:language", a: "x" }))).toBeNull();
    // A release comparison is not a group comparison.
    const released = grouped();
    released.request.compare = { mode: "before_marker" };
    expect(compareGroups(released)).toBeNull();
  });

  it("asks about the gap, and writes the two levels with vs", () => {
    expect(questionOf(grouped())).toBe(
      "Why is Task completion lower on Spanish than on English?",
    );
    expect(shortQuestionOf(grouped())).toBe(
      "Why is Task completion lower on Spanish?",
    );
    // The group held against first, as the design's tooltip writes it.
    expect(deltaTip(grouped())).toBe(
      "92% vs 61% · English, Nov 18 – Dec 1 vs Spanish, Nov 18 – Dec 1",
    );
    const topic = { type: "topic_measure", id: "resolution_rate" };
    expect(groupSides(grouped(SPLIT, topic))).toEqual({
      before: "English sessions, Nov 18 – Dec 1",
      after: "Spanish sessions, Nov 18 – Dec 1",
    });
    expect(groupSides(explanation())).toBeNull();
  });

  it("asks whether the groups differ when no real gap was found", () => {
    const base = grouped();
    const flat = {
      ...base,
      result: {
        ...base.result,
        change: { onset: null, segments: [], is_noise: true },
      },
    };
    expect(questionOf(flat)).toBe(
      "Is Task completion different on Spanish and English?",
    );
    // The page's heading names both groups too: one alone does not say
    // what it was held against.
    expect(shortQuestionOf(flat)).toBe(
      "Is Task completion different on Spanish and English?",
    );
  });

  it("names the cause after what the headline rules out", () => {
    const result = {
      family: "agent",
      verdict: {
        kind: "cause",
        headline: "Not the prompt. Spanish on Model m-new · 32 of 35 points",
      },
    };
    expect(verdictCause(result)).toEqual({
      role: "Cause",
      name: "Spanish on Model m-new",
    });
  });

  it("reads both groups over the same days, with no day it started", () => {
    expect(changeDayWindows(grouped())).toEqual({
      before: "Nov 18 – Dec 1",
      after: "Nov 18 – Dec 1",
      from: "",
    });
  });

  it("names the waterfall's ends by the groups", () => {
    const model = waterfallModel({
      cause_event_id: null,
      verdict: { kind: "cause" },
      series: { unit: "%" },
      waterfall: [
        { kind: "anchor", label: "English", value: 90, group: "b" },
        { kind: "step", label: "Model m-new", d: -32, event_id: null },
        { kind: "rest", label: "Not explained", d: -3, leads: null },
        { kind: "anchor", label: "Spanish", value: 55, group: "a" },
      ],
    });
    const labels = model.columns.map((column) => column.label);
    expect(labels).toEqual([
      "English",
      "Model m-new",
      "Not explained",
      "Spanish",
    ]);
  });

  it("asks a question again as two groups, without a release or a day", () => {
    const body = {
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: "2026-11-18T00:00:00Z",
      end: "2026-12-02T00:00:00Z",
      bucket: "day",
      compare: "before_marker",
      marker_id: "m1",
      split_at: "2026-11-25T00:00:00Z",
      scope: {
        filters: [
          { key: "attr:language", op: "eq", value: "German" },
          { key: "service_name", op: "eq", value: "api" },
        ],
      },
    };
    expect(groupsRequest(body, { ...SPLIT, a: " Spanish " })).toEqual({
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: "2026-11-18T00:00:00Z",
      end: "2026-12-02T00:00:00Z",
      bucket: "day",
      compare: "groups",
      split: SPLIT,
      scope: { filters: [{ key: "service_name", op: "eq", value: "api" }] },
    });
    expect(groupsRequest(body, { ...SPLIT, b: "spanish" })).toBeNull();
    expect(groupsRequest(body, { ...SPLIT, key: "" })).toBeNull();
    expect(groupsRequest(null, SPLIT)).toBeNull();
  });
});

describe("A number over every topic that moved with who asked", () => {
  // The design's story C: 75.1% → 70.7%; new topics −2.5 points, the
  // topics already asked −1.9; had last week's requests come in, 73.2%.
  const MIX = {
    before: 75.1,
    after: 70.7,
    delta: -4.4,
    new_part: -2.5,
    same_part: -1.9,
    counterfactual: 73.2,
    shares: [
      {
        topic_id: "refund",
        name: "Refund status",
        before: 31,
        after: 28,
        new: false,
      },
      {
        topic_id: "cancel",
        name: "Cancel subscription",
        before: 0,
        after: 6,
        new: true,
      },
      { topic_id: "odd", name: "", before: 1, after: 1 },
    ],
  };
  const mixed = (mix = MIX, kind = "mix") => ({
    verdict: { kind },
    cause_event_id: "traffic:cancel",
    decompose: { mix },
  });

  it("splits the move into new and same requests, with the what-if", () => {
    expect(mixModel(mixed(), true)).toEqual({
      parts: [
        {
          key: "new",
          label: "Different requests came in",
          short: "New requests",
          value: -2.5,
        },
        {
          key: "same",
          label: "Same requests handled worse",
          short: "Same requests",
          value: -1.9,
          worse: true,
        },
      ],
      counterfactual: 73.2,
    });
  });

  it("says the same requests were handled better when they went the other way", () => {
    const model = mixModel(
      mixed({ ...MIX, same_part: 0.4, delta: -2.1 }),
      true,
    );
    expect(model.parts[1].label).toBe("Same requests handled better");
    expect(model.parts[1].worse).toBe(false);
    // With no tone given, a fall is worse.
    expect(mixModel(mixed()).parts[1].label).toBe(
      "Same requests handled worse",
    );
  });

  it("draws nothing on any other verdict or without both parts", () => {
    expect(mixModel(mixed(MIX, "cause"), true)).toBeNull();
    expect(mixModel(mixed({ ...MIX, same_part: null }), true)).toBeNull();
    expect(mixModel({ verdict: { kind: "mix" } }, true)).toBeNull();
    expect(
      mixModel(mixed({ ...MIX, counterfactual: null }), true).counterfactual,
    ).toBeNull();
  });

  it("lists which requests came in, in the cause's row only", () => {
    expect(mixShares(mixed(), "traffic:cancel")).toEqual([
      {
        key: "refund",
        name: "Refund status",
        before: 31,
        after: 28,
        isNew: false,
      },
      {
        key: "cancel",
        name: "Cancel subscription",
        before: 0,
        after: 6,
        isNew: true,
      },
    ]);
    expect(mixShares(mixed(), "prompt:v24")).toEqual([]);
    expect(mixShares(mixed(MIX, "cause"), "traffic:cancel")).toEqual([]);
  });
});
