import { describe, expect, it } from "vitest";
import {
  GROUP,
  GROUP_TIP,
  GROUP_TITLE,
  LIST_POLL_MS,
  familyWord,
  groupExplanations,
  hiddenRuns,
  listPollInterval,
  readMove,
  rowChip,
  rowLine,
  runBadge,
  shareLines,
  shareText,
  startBody,
  startWindow,
  subjectHint,
  truthNote,
} from "../whyList";
import { changeRow, eventRoles, movedCount } from "../whatChanged";
import { snapshotNotes, windowText } from "../whyApi";
import { explanation } from "./whyFixtures";

// List rows shaped like GET /tracer/why/explanations/?project_id=: the
// summary of each explanation, with no snapshot.
const row = (overrides = {}) => ({
  id: "e1",
  project_id: "p1",
  status: "completed",
  stage: "done",
  metric: { type: "system_metric", id: "error_rate" },
  label: "error rate",
  window: {},
  headline: "Prompt v2.4 · 30 of 31 points",
  family: "agent",
  confidence: "likely",
  truth_status: "still_true",
  truth_checked_at: null,
  recovered_at: null,
  snapshot_at: "2026-12-02T00:00:00+00:00",
  created_at: "2026-12-01T23:50:00+00:00",
  ...overrides,
});

const ids = (rows) => rows.map((r) => r.id);

describe("groupExplanations", () => {
  it("puts each saved explanation in its group, newest first", () => {
    const groups = groupExplanations([
      row({ id: "a", family: "agent" }),
      row({ id: "b", family: "noise", headline: "Not a real change" }),
      row({ id: "c", family: "users" }),
      row({ id: "d", status: "running", headline: null, family: null }),
      row({ id: "e", family: "measurement" }),
      row({ id: "f", status: "failed", headline: null, family: null }),
      row({ id: "g", status: "pending", snapshot_at: null }),
    ]);
    expect(ids(groups[GROUP.MOVED])).toEqual(["a", "c", "e"]);
    expect(ids(groups[GROUP.NOISE])).toEqual(["b"]);
    expect(ids(groups[GROUP.UNFINISHED])).toEqual(["d", "f", "g"]);
    expect(groups[GROUP.UNEXPLAINED]).toEqual([]);
    expect(groups[GROUP.HISTORY]).toEqual([]);
  });

  it("keeps explanations whose number moved before the week as saved history", () => {
    const since = "2026-11-30T11:00:00Z";
    const ended = (end) => ({ start: "2026-11-01T00:00:00+00:00", end });
    // Read recently, over days that end this week, but its number moved
    // last month: its snapshot's onset says so.
    const snapshot = explanation({ id: "onset" });
    const groups = groupExplanations(
      [
        row({ id: "this-week", window: ended("2026-12-05T00:00:00+00:00") }),
        row({ id: "last-month", window: ended("2026-11-15T00:00:00+00:00") }),
        row({ id: "onset", window: ended("2026-12-05T00:00:00+00:00") }),
        row({
          id: "old-noise",
          family: "noise",
          window: ended("2026-11-30T10:00:00+00:00"),
        }),
        row({ id: "undated" }),
        row({
          id: "old-run",
          status: "failed",
          window: ended("2026-11-15T00:00:00+00:00"),
        }),
      ],
      since,
      new Map([["onset", snapshot]]),
    );
    expect(GROUP_TITLE[GROUP.HISTORY]).toBe("Saved history");
    expect(ids(groups[GROUP.HISTORY])).toEqual([
      "last-month",
      "onset",
      "old-noise",
    ]);
    expect(ids(groups[GROUP.MOVED])).toEqual(["this-week", "undated"]);
    expect(groups[GROUP.NOISE]).toEqual([]);
    expect(ids(groups[GROUP.UNFINISHED])).toEqual(["old-run"]);
  });

  it("shows one card a number: runs of the same move share it", () => {
    const ran = (id, overrides = {}) =>
      row({
        id,
        metric: {
          type: "topic_measure",
          id: "resolution_rate",
          topic_id: "t1",
          lens: "want",
        },
        window: {
          start: "2026-12-04T00:00:00+00:00",
          end: "2026-12-18T10:00:00+00:00",
        },
        ...overrides,
      });
    // Snapshots say where each number started to move.
    const onset = (id, t) =>
      explanation({
        id,
        request: {
          ...explanation().request,
          metric: ran(id).metric,
          scope: {},
        },
        result: {
          change: {
            ...explanation().result.change,
            onset: { ...explanation().result.change.onset, t },
          },
          // Each found the drop by itself, naming no cause.
          cause_event_id: null,
        },
      });
    // A run around the release shipped at 23:59 and runs that found the
    // break at the next midnight, or just after, read the same drop.
    const snapshots = new Map([
      ["newest", onset("newest", "2026-12-11T23:59:00+00:00")],
      ["saved", onset("saved", "2026-12-12T00:00:00+00:00")],
      ["older", onset("older", "2026-12-12T02:00:00+00:00")],
      // The same drop, found a day later by another run.
      ["next-day", onset("next-day", "2026-12-13T00:00:00+00:00")],
      ["other-day", onset("other-day", "2026-12-15T05:00:00+00:00")],
    ]);
    const groups = groupExplanations(
      [
        ran("newest"),
        ran("saved", { saved_at: "2026-12-18T11:00:00+00:00" }),
        ran("older"),
        ran("next-day"),
        ran("other-day"),
        row({ id: "elsewhere" }),
      ],
      null,
      snapshots,
    );
    // The four runs of the Dec 12 drop show once, as the saved one; a move
    // two or more days later and another number keep their own cards.
    expect(ids(groups[GROUP.MOVED])).toEqual([
      "saved",
      "other-day",
      "elsewhere",
    ]);
  });

  it("joins one number's runs whose moves are a day apart, newest first", () => {
    const at = (id, t, cause = null) =>
      explanation({
        id,
        result: {
          change: {
            ...explanation().result.change,
            onset: { ...explanation().result.change.onset, t },
          },
          cause_event_id: cause,
        },
      });
    const groups = groupExplanations(
      [row({ id: "dec14" }), row({ id: "dec13" }), row({ id: "dec10" })],
      null,
      new Map([
        ["dec14", at("dec14", "2026-12-14T00:00:00+00:00")],
        ["dec13", at("dec13", "2026-12-13T00:00:00+00:00")],
        ["dec10", at("dec10", "2026-12-10T00:00:00+00:00")],
      ]),
    );
    expect(ids(groups[GROUP.MOVED])).toEqual(["dec14", "dec10"]);
  });

  it("joins runs that name the same cause, fronted by one that names it", () => {
    const at = (id, t, cause = null) =>
      explanation({
        id,
        result: {
          change: {
            ...explanation().result.change,
            onset: { ...explanation().result.change.onset, t },
          },
          cause_event_id: cause,
        },
      });
    const v24 = "prompt:v24:20261213T0000";
    const groups = groupExplanations(
      [
        // The newest run found only timing, around the release at 23:59.
        row({ id: "unsure", family: null, headline: "Not sure yet" }),
        row({ id: "dec16" }),
        row({ id: "dec13" }),
      ],
      null,
      new Map([
        ["unsure", at("unsure", "2026-12-12T23:59:00+00:00")],
        // Compare's "Previous 7 days" split the same drop at Dec 16.
        ["dec16", at("dec16", "2026-12-16T00:00:00+00:00", v24)],
        ["dec13", at("dec13", "2026-12-13T00:00:00+00:00", v24)],
      ]),
    );
    // One Refund status card, and it names Prompt v2.4.
    expect(ids(groups[GROUP.MOVED])).toEqual(["dec16"]);
  });

  it("joins runs that name one change by ids read at different hours", () => {
    // A change's id carries the hour it was read at: a Custom split at
    // Dec 16 read Prompt v2.4 as ...T0000, the run from the onset as
    // ...T2359. Both name Prompt v2.4, so they are one card.
    const at = (id, t, cause) =>
      explanation({
        id,
        result: {
          change: {
            ...explanation().result.change,
            onset: { ...explanation().result.change.onset, t },
          },
          cause_event_id: cause,
          events: [{ id: cause, kind: "prompt", label: "Prompt v2.4", at: t }],
        },
      });
    const groups = groupExplanations(
      [row({ id: "custom" }), row({ id: "onset" })],
      null,
      new Map([
        ["custom", at("custom", "2026-12-16T00:00:00+00:00", "p:T0000")],
        ["onset", at("onset", "2026-12-13T00:00:00+00:00", "p:T2359")],
      ]),
    );
    expect(ids(groups[GROUP.MOVED])).toEqual(["custom"]);
  });

  it("shows one noise card for one number over days ending a day apart", () => {
    const noise = (id, end, metric = { type: "topic_measure", id: "x" }) =>
      row({
        id,
        family: "noise",
        metric,
        window: { start: "2026-12-06T00:00:00+00:00", end },
      });
    const groups = groupExplanations([
      noise("newest", "2026-12-20T00:00:00+00:00"),
      noise("same", "2026-12-20T00:00:00+00:00"),
      noise("day-before", "2026-12-19T00:00:00+00:00"),
      noise("week-before", "2026-12-13T00:00:00+00:00"),
      noise("other", "2026-12-20T00:00:00+00:00", {
        type: "system_metric",
        id: "error_rate",
      }),
    ]);
    expect(ids(groups[GROUP.NOISE])).toEqual([
      "newest",
      "week-before",
      "other",
    ]);
  });

  it("keeps the saved noise run over a newer unsaved one of the same number", () => {
    const noise = (id, end, saved_at = null) =>
      row({
        id,
        family: "noise",
        saved_at,
        metric: { type: "topic_measure", id: "x" },
        window: { start: "2026-12-06T00:00:00+00:00", end },
      });
    const groups = groupExplanations([
      noise("newer", "2026-12-20T00:00:00+00:00"),
      noise("saved", "2026-12-19T12:00:00+00:00", "2026-12-19T13:00:00Z"),
      noise("older", "2026-12-19T00:00:00+00:00"),
    ]);
    expect(ids(groups[GROUP.NOISE])).toEqual(["saved"]);
  });

  it("names the group of working and failed runs for both", () => {
    expect(GROUP_TITLE[GROUP.UNFINISHED]).toBe("In progress or failed");
  });

  it("names the noise group as the design does, with what it holds in its tip", () => {
    expect(GROUP_TITLE[GROUP.NOISE]).toBe("Not a real change");
    expect(GROUP_TIP[GROUP.NOISE]).toBe("Moves inside the normal range");
    expect(GROUP_TIP[GROUP.MOVED]).toBeUndefined();
  });

  it("keeps a completed explanation with no cause found with the moves", () => {
    const groups = groupExplanations([
      row({ id: "a", family: null, headline: "Not sure yet" }),
    ]);
    expect(ids(groups[GROUP.MOVED])).toEqual(["a"]);
  });

  it("leaves the unexplained group empty without change events", () => {
    const groups = groupExplanations([
      row({ id: "a", family: null, headline: null, confidence: null }),
      row({ id: "b", family: "noise" }),
    ]);
    expect(groups[GROUP.UNEXPLAINED]).toEqual([]);
  });

  it.each([
    ["nothing", undefined],
    ["null", null],
    ["an object", { explanations: [] }],
  ])("gives empty groups for %s", (_label, rows) => {
    const groups = groupExplanations(rows);
    Object.values(groups).forEach((group) => expect(group).toEqual([]));
  });

  it("leaves out rows with no id, and rows that are not objects", () => {
    const groups = groupExplanations([
      null,
      "e1",
      row({ id: null }),
      row({ id: "" }),
      row({ id: undefined }),
      row({ id: "kept" }),
    ]);
    expect(ids(groups[GROUP.MOVED])).toEqual(["kept"]);
  });
});

describe("rowLine", () => {
  it("is the headline alone, on one line", () => {
    expect(rowLine(row())).toBe("Prompt v2.4 · 30 of 31 points");
    expect(rowLine(row({ headline: "Prompt\n v2.4" }))).toBe("Prompt v2.4");
  });

  it("keeps a ten-word headline to ten words", () => {
    const headline = "one two three four five six seven eight nine ten";
    const line = rowLine(row({ headline, confidence: "timing_only" }));
    expect(line).toBe(headline);
    expect(line.split(/\s+/)).toHaveLength(10);
  });

  it("cuts a longer headline to its first ten words", () => {
    const words = "one two three four five six seven eight nine ten";
    expect(rowLine(row({ headline: `${words} eleven twelve` }))).toBe(words);
    // A cut never leaves a separator at the end.
    expect(rowLine(row({ headline: "a b c d e f g h i j · k" }))).toBe(
      "a b c d e f g h i j",
    );
    expect(rowLine(row({ headline: `${words} · 31` }))).toBe(words);
  });

  it("says what a grey card found under the noise group's title", () => {
    const noise = row({ family: "noise", headline: "Not a real change" });
    // The group says "Not a real change"; the grey card's line says why, as
    // the design's feed card does.
    expect(rowLine(noise, GROUP.NOISE)).toBe("Inside the normal range");
    // Its snapshot, once read, says whether there was a range to be inside.
    const read = (normal_band) => ({ result: { change: { normal_band } } });
    expect(rowLine(noise, GROUP.NOISE, read({ lo: 80, hi: 95 }))).toBe(
      "Inside the normal range",
    );
    expect(rowLine(noise, GROUP.NOISE, read({ lo: null, hi: null }))).toBe(
      "No lasting change",
    );
    // In saved history no title says it: the card does.
    expect(rowLine(noise, GROUP.HISTORY)).toBe("Not a real change");
    expect(rowLine(noise)).toBe("Not a real change");
    // A last point outside its range is not "inside" it: its own words.
    expect(
      rowLine(
        row({ family: "noise", headline: "Not a lasting change" }),
        GROUP.NOISE,
      ),
    ).toBe("Not a lasting change");
  });

  it("is empty with no headline", () => {
    expect(rowLine(row({ headline: null }))).toBe("");
    expect(rowLine(row({ headline: "  " }))).toBe("");
    expect(rowLine(null)).toBe("");
  });
});

describe("familyWord", () => {
  it("names the family for the row's eyebrow, noise as the design does", () => {
    expect(familyWord(row())).toBe("Your agent changed");
    expect(familyWord(row({ family: "measurement" }))).toBe(
      "How it's measured changed",
    );
    expect(familyWord(row({ family: "noise" }))).toBe("Normal ups and downs");
    expect(familyWord(row({ family: "other" }))).toBe("");
    expect(familyWord(null)).toBe("");
  });

  it("says Not sure yet for a run that found no cause, once its snapshot is read", () => {
    const unsure = row({ family: null, headline: "Not sure yet" });
    const read = (kind) => ({ result: { verdict: { kind } } });
    expect(familyWord(unsure)).toBe("");
    expect(familyWord(unsure, read("unknown"))).toBe("Not sure yet");
    expect(familyWord(unsure, read("timing"))).toBe("Not sure yet");
    expect(familyWord(unsure, read("cause"))).toBe("");
    // A family the row has wins.
    expect(familyWord(row(), read("unknown"))).toBe("Your agent changed");
  });
});

describe("readMove and the moved group", () => {
  const moving = {
    result: {
      change: {
        onset: { t: "2026-12-01T00:00:00Z", delta: -31 },
        segments: [{ mean: 92 }, { mean: 61 }],
      },
    },
  };
  // A topic explanation started under a filter that matched nothing.
  const unread = {
    result: {
      family: null,
      change: null,
      series: { points: [] },
      verdict: { kind: "unknown", headline: "No topic readings" },
    },
  };

  it("reads a move only from a change with a size and a level before it", () => {
    const noise = { ...moving.result.change, is_noise: true };
    const noLevel = { onset: { delta: 2 } };
    expect(readMove(moving)).toBe(true);
    expect(readMove(unread)).toBe(false);
    expect(readMove({ result: { change: noise } })).toBe(false);
    expect(readMove({ result: { change: noLevel } })).toBe(false);
    expect(readMove(null)).toBe(false);
  });

  it("keeps a completed run with no number read out of Moved your numbers", () => {
    const groups = groupExplanations(
      [
        row({ id: "moved", family: "agent" }),
        row({ id: "empty", family: null, headline: "No topic readings" }),
        row({ id: "unread-yet", family: null }),
      ],
      null,
      new Map([
        ["moved", moving],
        ["empty", unread],
      ]),
    );
    // Not read yet: it stays with the moves until its snapshot says.
    expect(ids(groups[GROUP.MOVED])).toEqual(["moved", "unread-yet"]);
    expect(ids(groups[GROUP.TOO_FEW])).toEqual(["empty"]);
    expect(groups[GROUP.UNFINISHED]).toEqual([]);
  });

  it("keeps an answer of too few to tell apart from the runs that broke", () => {
    const tooFew = {
      result: {
        family: null,
        change: { ...moving.result.change, is_noise: true, thin: true },
        verdict: { kind: "noise", headline: "Too few to tell" },
      },
    };
    const groups = groupExplanations(
      [
        row({ id: "few", family: null, headline: "Too few to tell" }),
        row({ id: "broke", status: "failed", family: null, headline: null }),
        row({ id: "working", status: "running", family: null, headline: null }),
      ],
      null,
      new Map([["few", tooFew]]),
    );
    expect(ids(groups[GROUP.TOO_FEW])).toEqual(["few"]);
    expect(ids(groups[GROUP.UNFINISHED])).toEqual(["broke", "working"]);
    expect(GROUP_TITLE[GROUP.TOO_FEW]).toBe("Not enough data");
  });

  it("counts the moves as the server's changes summary does", () => {
    // The runs test_the_moved_count_follows_the_lists_rules saves, as the
    // list and their details read them; the server counts 5 for them.
    const since = Date.parse("2026-12-07T00:00:00Z");
    const at = (days, hours = 0) =>
      new Date(since + (days * 24 + hours) * 3600 * 1000).toISOString();
    const moved = (t) => ({
      onset: { t, delta: -31 },
      segments: [{ mean: 92 }, { mean: 61 }],
    });
    const runs = [
      // Named a cause, read no move: placed at its onset, a day in.
      ["named", "error_rate", at(6), { change: { onset: { t: at(1) } } }],
      ["later", "error_rate", at(6), { change: moved(at(6)) }],
      // Made before the window; its days end inside it.
      [
        "early",
        "latency_p95",
        at(0, 20),
        {
          change: { onset: { t: at(0, 2) } },
          sources: [{ state: "cause" }],
        },
      ],
      // No time at all: a card of its own.
      ["no-time", "cost", null, { change: null, cause_event_id: "prompt:b" }],
      // A topic's number under two filters of the same count.
      ["filters-a", "resolution_rate", at(6), { change: moved(at(3)) }],
      ["filters-b", "resolution_rate", at(6), { change: moved(at(3, 2)) }],
      ["unread", "span_count", at(6), { family: null, change: null }],
    ];
    const metricOf = (id) => ({
      type: "system_metric",
      id,
      ...(id === "resolution_rate" ? { topic_id: "t1" } : {}),
    });
    const snapshots = new Map(
      runs.map(([id, measure, end, result]) => [
        id,
        {
          request: {
            metric: metricOf(measure),
            ...(end ? { window: { end } } : {}),
            ...(measure === "resolution_rate"
              ? { scope: { filter_count: 2 } }
              : {}),
          },
          result: {
            family: "agent",
            cause_event_id: id === "named" ? "prompt:a" : null,
            ...result,
          },
        },
      ]),
    );
    const groups = groupExplanations(
      [
        ...runs.map(([id, measure, , result]) =>
          row({
            id,
            metric: metricOf(measure),
            family: "family" in result ? result.family : "agent",
          }),
        ),
        row({ id: "noise", family: "noise" }),
      ],
      new Date(since).toISOString(),
      snapshots,
    );
    expect(ids(groups[GROUP.MOVED])).toEqual([
      "named",
      "later",
      "early",
      "no-time",
      "filters-a",
    ]);
    expect(ids(groups[GROUP.TOO_FEW])).toEqual(["unread"]);
    expect(ids(groups[GROUP.NOISE])).toEqual(["noise"]);
  });
});

describe("a number asked about twice", () => {
  const SINCE = "2026-12-08T00:00:00Z";
  const [PROMPT, MODEL, KB] = [
    "prompt:v24:20261212T0900",
    "model:mini:20261212T1000",
    "kb:faq:20261212T1100",
  ];
  const lane = (state, id) => ({
    source: id.split(":")[0],
    state,
    event_id: id,
  });
  const run = (id, day, result, saved = false) => ({
    ...row({ id, family: result.family, saved_at: saved ? SINCE : null }),
    request: {
      metric: { type: "system_metric", id: "error_rate" },
      window: { start: SINCE, end: "2026-12-20T00:00:00Z" },
    },
    result: {
      change: {
        onset: { t: `2026-12-${day}T00:00:00Z`, delta: -31 },
        segments: [{ mean: 92 }, { mean: 61 }],
      },
      ...result,
    },
  });
  const older = (saved) =>
    run(
      "older",
      "12",
      {
        family: "agent",
        cause_event_id: PROMPT,
        sources: [lane("cause", PROMPT), lane("partly", KB)],
      },
      saved,
    );
  const namesTheModel = {
    family: "agent",
    cause_event_id: MODEL,
    sources: [lane("not_it", PROMPT), lane("cause", MODEL)],
  };
  const couldNotTell = { family: null, sources: [lane("not_tested", PROMPT)] };
  const listed = [
    { id: PROMPT, kind: "prompt", at: "2026-12-12T09:00:00Z" },
    { id: MODEL, kind: "model", at: "2026-12-12T10:00:00Z" },
    { id: KB, kind: "kb", at: "2026-12-12T11:00:00Z" },
  ];
  const read = (...runs) => {
    const snapshots = new Map(runs.map((one) => [one.id, one]));
    const hidden = hiddenRuns(runs, SINCE, snapshots);
    const groups = groupExplanations(runs, SINCE, snapshots);
    const roles = eventRoles(runs, hidden);
    return {
      cards: ids(groups[GROUP.MOVED]),
      hidden: [...hidden],
      count: movedCount(listed, roles, true),
      labels: listed.map((event) => {
        const { role, explanationId } = changeRow(event, roles, true);
        return [role, explanationId];
      }),
    };
  };

  // The server's
  // test_the_badge_leaves_out_what_an_answer_the_page_no_longer_shows_named
  // reads the same runs and counts the same.
  it.each([
    ["the newer names another change", namesTheModel, "12", false, 1, "newer"],
    ["the older one is saved", namesTheModel, "12", true, 2, "older"],
    ["the newer could not tell", couldNotTell, "12", false, 2, "older"],
  ])(
    "counts only what the run its card shows named: %s",
    (_, newer, day, saved, count, card) => {
      const found = read(run("newer", day, newer), older(saved));
      expect(found.cards).toEqual([card]);
      expect(found.hidden).toEqual([card === "newer" ? "older" : "newer"]);
      expect(found.count).toBe(count);
    },
  );

  it("counts what each run named when they read two moves", () => {
    const found = read(run("newer", "16", namesTheModel), older(false));
    expect(found.cards).toEqual(["newer", "older"]);
    expect(found.hidden).toEqual([]);
    expect(found.count).toBe(3);
  });

  it("labels each change by the run that still says something of it", () => {
    const { labels } = read(run("newer", "12", namesTheModel), older(false));
    expect(labels).toEqual([
      ["No effect found", "newer"],
      ["Cause", "newer"],
      // Named only by the answer the newer one replaced.
      ["Not explained", null],
    ]);
  });

  it("reads saved history alike", () => {
    // Both moved before the days the page covers.
    const early = [
      run("newer", "05", namesTheModel),
      run("older", "05", couldNotTell),
    ];
    expect(read(...early).hidden).toEqual(["older"]);
    // Moves of two days, one on each side of the first day covered: a card
    // and a line of saved history, so neither is behind the other.
    const apart = [
      run("newer", "08", namesTheModel),
      run("older", "07", couldNotTell),
    ];
    expect(read(...apart).hidden).toEqual([]);
  });
});

describe("rowChip", () => {
  it.each([
    ["likely", "Likely"],
    ["timing_only", "Only timing so far"],
    ["cant_separate", "Can't separate yet"],
    ["very_likely", null],
    ["unknown", null],
    [null, null],
  ])("for %s confidence", (confidence, chip) => {
    expect(rowChip(row({ confidence }))).toBe(chip);
  });

  it("says nothing the headline already says", () => {
    expect(
      rowChip(
        row({
          headline: "Can't separate yet: 2 changes landed together",
          confidence: "cant_separate",
        }),
      ),
    ).toBeNull();
    expect(rowChip(null)).toBeNull();
  });

  it("says Likely, as the page does, once a finished re-score backs the eval change", () => {
    // Saved "Only timing so far"; Tone v4 took all 12 points on the same
    // traces, so the page reads "Likely" and the card now says so too.
    const saved = row({
      headline: "Eval changed: Tone v4",
      confidence: "timing_only",
    });
    const snapshot = {
      ...saved,
      result: { family: "measurement", confidence: "timing_only", checks: [] },
      rescore: {
        id: "r1",
        status: "completed",
        old: { label: "Tone v3" },
        new: { label: "Tone v4" },
        scores: {
          before: { old: 91, new: 79, n: 200 },
          after: { old: 91, new: 79, n: 200 },
        },
        split: { eval: -12, rows: 0, reported: -12 },
      },
    };
    expect(rowChip(saved)).toBe("Only timing so far");
    expect(rowChip(saved, snapshot)).toBe("Likely");
    // A snapshot with no re-score keeps the saved word.
    expect(rowChip(saved, { ...snapshot, rescore: null })).toBe(
      "Only timing so far",
    );
  });
});

describe("truthNote", () => {
  it("says a saved change still holds, or the day it recovered", () => {
    const checked = row({ truth_checked_at: "2026-12-04T06:00:00+00:00" });
    expect(
      truthNote(checked, Date.parse("2026-12-05T10:00:00Z")),
    ).toMatchObject({ key: "still_true", text: "Still true on Dec 4" });
    expect(
      truthNote(
        row({
          truth_status: "recovered",
          recovered_at: "2026-12-03T05:00:00+00:00",
        }),
      ),
    ).toMatchObject({ key: "recovered", text: "Recovered on Dec 3" });
  });

  it("does not say a change still holds when nothing newer showed it", () => {
    const now = Date.parse("2027-01-10T10:00:00Z");
    // Checked only as it was saved, or never.
    const saved = row({ truth_checked_at: row().snapshot_at });
    expect(truthNote(saved, Date.parse("2026-12-02T01:00:00Z"))).toBeNull();
    expect(truthNote(row(), now)).toBeNull();
    // The checks ended 30 days after it was saved.
    const old = row({ truth_checked_at: "2027-01-01T00:00:00+00:00" });
    expect(truthNote(old, now)).toBeNull();
  });

  it("says nothing when unknown, or for noise", () => {
    const now = Date.parse("2026-12-05T10:00:00Z");
    const checked = (fields) =>
      truthNote(
        row({ truth_checked_at: "2026-12-04T06:00:00+00:00", ...fields }),
        now,
      );
    expect(checked()).not.toBeNull();
    expect(checked({ truth_status: "unknown" })).toBeNull();
    expect(checked({ truth_status: null })).toBeNull();
    expect(checked({ family: "noise" })).toBeNull();
    expect(truthNote(null)).toBeNull();
  });
});

describe("windowText", () => {
  it("gives the window's first and last day; its end is exclusive", () => {
    expect(
      windowText({
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
      }),
    ).toBe("Nov 18 – Dec 1");
  });

  it("is empty for a missing or partial window", () => {
    expect(windowText({})).toBe("");
    expect(windowText(null)).toBe("");
    expect(windowText({ start: "2026-11-18T00:00:00+00:00" })).toBe("");
  });
});

describe("runBadge", () => {
  it.each([
    ["pending", { status: "queued", label: "Queued" }],
    ["running", { status: "running", label: "Running" }],
    ["failed", { status: "failed", label: "Failed" }],
    ["completed", null],
    [undefined, null],
  ])("for a %s run", (status, badge) => {
    expect(runBadge(row({ status }))).toEqual(badge);
  });
});

describe("a saved snapshot's date", () => {
  it("says when the numbers are from", () => {
    expect(snapshotNotes(row())).toEqual([
      expect.objectContaining({
        key: "snapshot",
        text: "Numbers as of Dec 2, 00:00 UTC",
        tip: "When these numbers are from",
      }),
    ]);
  });

  it("says nothing before the snapshot is saved", () => {
    expect(snapshotNotes(row({ snapshot_at: null }))).toEqual([]);
  });

  it("adds the day the change recovered, or that it did", () => {
    const notes = snapshotNotes(
      row({
        truth_status: "recovered",
        recovered_at: "2026-12-03T05:00:00+00:00",
      }),
    );
    expect(notes.map((note) => note.text)).toEqual([
      "Numbers as of Dec 2, 00:00 UTC",
      "Recovered on Dec 3",
    ]);
    expect(
      snapshotNotes(row({ truth_status: "recovered", recovered_at: null }))[1]
        .text,
    ).toBe("Recovered");
  });

  it("says nothing about an unknown or still-true status", () => {
    ["unknown", "still_true", null].forEach((truth) => {
      expect(
        snapshotNotes(row({ truth_status: truth })).map((n) => n.key),
      ).toEqual(["snapshot"]);
    });
  });
});

describe("startBody", () => {
  it("asks about the whole days up to the next full hour, by the hour", () => {
    const now = Date.parse("2026-12-05T10:20:00Z");
    expect(
      startBody({ projectId: "p1", metricId: "error_rate", days: 14, now }),
    ).toEqual({
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: "2026-11-21T11:00:00.000Z",
      end: "2026-12-05T11:00:00.000Z",
      bucket: "hour",
    });
  });

  it("keeps an end already on the hour", () => {
    const now = Date.parse("2026-12-05T10:00:00Z");
    const body = startBody({ projectId: "p1", metricId: "cost", days: 7, now });
    expect(body.end).toBe("2026-12-05T10:00:00.000Z");
    expect(body.start).toBe("2026-11-28T10:00:00.000Z");
  });
});

describe("startWindow", () => {
  it("is the window a start's body asks about, for a topic's too", () => {
    const now = Date.parse("2026-12-05T10:20:00Z");
    expect(startWindow({ days: 7, now })).toEqual({
      start: "2026-11-28T11:00:00.000Z",
      end: "2026-12-05T11:00:00.000Z",
    });
    const body = startBody({ projectId: "p1", metricId: "cost", days: 7, now });
    expect({ start: body.start, end: body.end }).toEqual(
      startWindow({ days: 7, now }),
    );
  });
});

describe("subjectHint", () => {
  it("names a topic's explanation by its topic and lens", () => {
    const topic = {
      type: "topic_measure",
      id: "escalation_rate",
      topic_id: "t1",
      lens: "want",
      name: "Refund status",
    };
    expect(subjectHint({ metric: topic, label: "x" })).toEqual({
      topic: true,
      name: "Refund status",
      lens: "want",
    });
    // The page's own read names it the same way.
    expect(subjectHint({ request: { metric: topic } })).toEqual({
      topic: true,
      name: "Refund status",
      lens: "want",
    });
  });

  it("names any other by its number, as its card does", () => {
    expect(
      subjectHint({
        metric: { type: "system_metric", id: "error_rate" },
        label: "error rate",
      }),
    ).toEqual({ topic: false, name: "Error rate", lens: null });
    expect(subjectHint(explanation())).toEqual({
      topic: false,
      name: "Task completion",
      lens: null,
    });
  });

  it("names nothing it does not know", () => {
    expect(subjectHint(null)).toBeNull();
    expect(subjectHint({ metric: { type: "topic_measure" } })).toBeNull();
    expect(
      subjectHint({ metric: { type: "eval_metric", id: "c1" }, label: "" }),
    ).toBeNull();
  });
});

describe("listPollInterval", () => {
  const query = (status, rows) => ({ state: { status, data: rows } });

  it("reads again while a run in the list is working", () => {
    expect(
      listPollInterval(query("success", [row(), row({ status: "running" })])),
    ).toBe(LIST_POLL_MS);
    expect(
      listPollInterval(query("success", [row({ status: "pending" })])),
    ).toBe(LIST_POLL_MS);
  });

  it("stops when every run is done, or the read failed", () => {
    expect(
      listPollInterval(query("success", [row(), row({ status: "failed" })])),
    ).toBe(false);
    expect(listPollInterval(query("error", [row({ status: "running" })]))).toBe(
      false,
    );
    expect(listPollInterval(query("success", undefined))).toBe(false);
  });
});

describe("Share", () => {
  const LINK = "https://app.example/dashboard/insights/p1/reports/why/e1";
  const SESSION = "SESSION-TEXT refund for order 4411";

  const SENTENCE =
    "Prompt v2.4 caused almost all of the drop: it landed Nov 24, 22:10 UTC.";

  it("copies three lines: the question, the verdict sentence with how sure, the link", () => {
    expect(shareLines(explanation(), LINK)).toEqual([
      "Why did Task completion drop from 92% to 61%?",
      `${SENTENCE} Likely.`,
      LINK,
    ]);
    expect(shareText(explanation(), LINK).split("\n")).toHaveLength(3);
  });

  it("says what restoring the version before the cause should bring it to", () => {
    const plan = {
      template_id: "9a0b1c2d-0000-4000-8000-000000000007",
      cause: { id: "3f1c9a52-0000-4000-8000-000000000024", version: "v2.4" },
      restore: { id: "r1", version: "v2.3", is_default: false },
    };
    expect(shareLines(explanation({ prompt_restore: plan }), LINK)[1]).toBe(
      `${SENTENCE} Restoring v2.3 should bring it near 91%. Likely.`,
    );
    // Once restored, there is nothing left to bring back.
    const done = { ...plan, restore: { ...plan.restore, is_default: true } };
    expect(shareLines(explanation({ prompt_restore: done }), LINK)[1]).toBe(
      `${SENTENCE} Likely.`,
    );
  });

  it("keeps the headline with how sure when the snapshot has no sentence", () => {
    const base = explanation().result;
    const lines = shareLines(
      explanation({
        result: { verdict: { ...base.verdict, sentence: "" } },
      }),
      LINK,
    );
    expect(lines[1]).toBe("Prompt v2.4 · 30.2 of 31 points · Likely");
  });

  it("keeps session text out, wherever the snapshot holds it", () => {
    const text = shareText(
      explanation({
        error: SESSION,
        result: {
          checks: [{ id: "timing", state: "pass", text: SESSION }],
          behaviour: {
            summary: {
              rows: [{ key: "r", label: SESSION, a: 1, b: 2 }],
              path: { a: { steps: [{ name: SESSION }] } },
            },
          },
          example_pair: {
            before: {
              label: SESSION,
              turns: [{ role: "user", text: SESSION }],
            },
            after: {
              label: SESSION,
              turns: [{ role: "agent", text: SESSION }],
            },
          },
        },
      }),
      LINK,
    );
    expect(text).not.toContain("SESSION-TEXT");
    // The verdict is the server's templated sentence.
    expect(text).toContain(SENTENCE);
    expect(text.split("\n")).toHaveLength(3);
  });

  it("says how sure the page does, capped while a lane is not connected", () => {
    const lines = shareLines(
      explanation({
        result: { confidence: "very_likely", confidence_capped_by: [] },
      }),
      LINK,
    );
    expect(lines[1]).toBe(`${SENTENCE} Likely.`);
  });

  it("does not repeat how sure when the headline says it", () => {
    const lines = shareLines(
      {
        label: "error rate",
        headline: "Can't separate yet: 2 changes landed together",
        confidence: "cant_separate",
      },
      LINK,
    );
    expect(lines[1]).toBe("Can't separate yet: 2 changes landed together");
  });

  it("asks a topic's question by its topic, as the page and its card do", () => {
    const base = explanation();
    const metric = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
    };
    const topic = explanation({
      metric,
      request: { ...base.request, metric, label: "Resolution rate" },
    });
    expect(shareLines(topic, LINK)[0]).toBe(
      "Why did Refund status drop from 92% to 61%?",
    );
  });

  it("keeps the measure when it asks of a topic's other measure", () => {
    const base = explanation();
    const metric = {
      type: "topic_measure",
      id: "escalation_rate",
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
      measure_label: "Escalation rate",
    };
    const label = "Refund status · Escalation rate";
    const topic = explanation({
      metric,
      label,
      request: { ...base.request, metric, label },
    });
    expect(shareLines(topic, LINK)[0]).toBe(
      "Why did Refund status · Escalation rate drop from 92% to 61%?",
    );
  });

  it("reads a list row's summary when there is no snapshot", () => {
    const summary = { ...explanation(), result: undefined };
    expect(shareLines(summary, LINK)).toEqual([
      "Why did Task completion change?",
      "Prompt v2.4 · 30.2 of 31 points · Likely",
      LINK,
    ]);
  });

  it("stays three lines with nothing saved, and a headline across lines", () => {
    expect(shareLines({}, "")).toEqual([
      "Why did this number change?",
      "No verdict",
      "",
    ]);
    const lines = shareLines(
      explanation({
        result: { verdict: { kind: "cause", headline: "Prompt\nv2.4" } },
      }),
      LINK,
    );
    expect(lines[1]).toBe("Prompt v2.4 · Likely");
    expect(shareText(null, LINK).split("\n")).toHaveLength(3);
  });
});
