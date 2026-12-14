import { beforeEach, describe, expect, it, vi } from "vitest";

import * as apiSurface from "src/api/contracts/api-surface";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));

import axios from "src/utils/axios";
import {
  ALL_CHANGES_DAYS,
  NOT_EXPLAINED,
  UNKNOWN_ROLE,
  allChangesWindow,
  cardDelta,
  changeRow,
  countLine,
  eventRoles,
  fetchRecentChanges,
  occurrenceOf,
  readRange,
  roleOf,
  sparkModel,
  unnamedChanges,
} from "../whatChanged";
import { windowText } from "../whyApi";
import { PROMPT_EVENT, explanation } from "./whyFixtures";

const PATH = "/tracer/why/events/";
const RANGE = {
  start: "2026-11-23T11:00:00.000Z",
  end: "2026-12-07T11:00:00.000Z",
};

const event = (id, kind, at, label = id) => ({
  id,
  kind,
  at,
  label,
  ramp: null,
  origin: `${kind} on spans`,
  ref: "",
  diff: null,
});

const saved = (id, sources) => ({
  id,
  status: "completed",
  result: { sources },
});

// The prompt version the fixture's explanation names as its cause.
const VERSION = "3f1c9a52-0000-4000-8000-000000000024";
const OTHER_VERSION = "5b2e8d10-0000-4000-8000-000000000016";

// A prompt change on VERSION as the week's read gives it.
const change = (id, at) => ({
  id,
  kind: "prompt",
  at,
  label: "Prompt v2.4",
  ref: VERSION,
});

beforeEach(() => {
  vi.restoreAllMocks();
  vi.mocked(axios.get).mockReset();
});

describe("allChangesWindow", () => {
  it("covers the last 14 whole UTC days, today included", () => {
    expect(ALL_CHANGES_DAYS).toBe(14);
    expect(allChangesWindow(Date.parse("2026-12-07T10:20:00Z"))).toEqual({
      start: "2026-11-24T00:00:00.000Z",
      end: "2026-12-08T00:00:00.000Z",
    });
    // The days it names are the fourteen it reads.
    expect(
      windowText(allChangesWindow(Date.parse("2026-12-07T10:20:00Z"))),
    ).toBe("Nov 24 – Dec 7");
  });

  it("holds still through a UTC day", () => {
    const morning = allChangesWindow(Date.parse("2026-12-07T00:00:01Z"));
    expect(morning.end).toBe("2026-12-08T00:00:00.000Z");
    expect(allChangesWindow(Date.parse("2026-12-07T23:59:59Z"))).toEqual(
      morning,
    );
    // At midnight itself the new day has no time in it yet.
    expect(allChangesWindow(Date.parse("2026-12-07T00:00:00Z"))).toEqual({
      start: "2026-11-23T00:00:00.000Z",
      end: "2026-12-07T00:00:00.000Z",
    });
  });
});

describe("readRange", () => {
  it("asks for an end the server takes just after UTC midnight", () => {
    // Ten minutes into Dec 7 the window ends almost a day ahead: the read
    // ends a day less an hour ahead, room for a browser clock that runs
    // ahead of the server's.
    const now = Date.parse("2026-12-07T00:10:00Z");
    const range = allChangesWindow(now);
    expect(range.end).toBe("2026-12-08T00:00:00.000Z");
    expect(readRange(range, now)).toEqual({
      start: "2026-11-24T00:00:00.000Z",
      end: "2026-12-07T23:10:00.000Z",
    });
  });

  it("keeps the window as it is from an hour into the day", () => {
    const hour = Date.parse("2026-12-07T01:00:00Z");
    expect(readRange(allChangesWindow(hour), hour)).toEqual(
      allChangesWindow(hour),
    );
    const later = Date.parse("2026-12-07T10:20:00Z");
    expect(readRange(allChangesWindow(later), later)).toEqual(
      allChangesWindow(later),
    );
  });
});

describe("countLine", () => {
  const week = {
    start: "2026-11-30T11:00:00.000Z",
    end: "2026-12-07T11:00:00.000Z",
  };

  it("says how many changes this week, and on which days", () => {
    expect(countLine(9, week)).toBe("This week · 9 changes · Nov 30 – Dec 7");
    expect(countLine(1, week)).toBe("This week · 1 change · Nov 30 – Dec 7");
    expect(countLine(0, week)).toBe("This week · 0 changes · Nov 30 – Dec 7");
  });

  it("gives the week and its days alone without a count", () => {
    expect(countLine(null, week)).toBe("This week · Nov 30 – Dec 7");
    expect(countLine(undefined, week)).toBe("This week · Nov 30 – Dec 7");
    expect(countLine(3, null)).toBe("This week · 3 changes");
    expect(countLine(null, null)).toBe("This week");
  });
});

describe("fetchRecentChanges", () => {
  it("reads the window's changes with an id, oldest first", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        status: true,
        result: {
          sources: [{ source: "prompt", state: "connected" }],
          events: [
            event("b", "model", "2026-12-01T00:00:00Z"),
            { kind: "prompt", label: "no id" },
            event("a", "prompt", "2026-11-25T00:00:00Z"),
            event("c", "kb", "not a time"),
          ],
        },
      },
    });
    const events = await fetchRecentChanges("p1", RANGE);
    expect(events.map((e) => e.id)).toEqual(["a", "b", "c"]);
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      params: { project_id: "p1", ...RANGE },
      signal: undefined,
    });
  });

  it("gives nothing to show when a source could not be read", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          sources: [{ source: "model", state: "unavailable" }],
          events: [event("a", "prompt", "2026-11-25T00:00:00Z")],
        },
      },
    });
    await expect(fetchRecentChanges("p1", RANGE)).resolves.toBeNull();
  });

  it("gives a reply without a list as not known, and an empty list as none", async () => {
    vi.mocked(axios.get).mockResolvedValueOnce({ data: {} });
    await expect(fetchRecentChanges("p1", RANGE)).resolves.toBeNull();
    vi.mocked(axios.get).mockResolvedValueOnce({
      data: { result: { events: {} } },
    });
    await expect(fetchRecentChanges("p1", RANGE)).resolves.toBeNull();
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { events: [] } },
    });
    await expect(fetchRecentChanges("p1", RANGE)).resolves.toEqual([]);
  });

  it("fails the read, not the caller, while the path is not contracted", async () => {
    // Only here is the path refused; every other read resolves it for real.
    vi.spyOn(apiSurface, "apiPath").mockImplementation((template) => {
      throw new Error(`API path is not in generated contract: ${template}`);
    });
    await expect(fetchRecentChanges("p1", RANGE)).rejects.toThrow(
      /not in generated contract/,
    );
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("occurrenceOf", () => {
  it("names the change an id names, whatever minute it was seen at", () => {
    expect(occurrenceOf(PROMPT_EVENT)).toBe(
      "prompt:3f1c9a52-0000-4000-8000-000000000024",
    );
    expect(occurrenceOf("agent:release-42:7c1d2e3f:20261127T1000")).toBe(
      "agent:release-42:7c1d2e3f",
    );
    // A label moved onto a version has a name of its own.
    expect(occurrenceOf("prompt:label-17:20261125T1000")).toBe(
      "prompt:label-17",
    );
  });

  it("says nothing for an id that does not end in a minute", () => {
    [
      "prompt-version-24",
      "prompt:20261125T1000",
      "prompt:v24:2026-11-25",
      "",
      null,
      undefined,
      42,
    ].forEach((id) => expect(occurrenceOf(id)).toBe(""));
  });
});

describe("eventRoles", () => {
  it("gives each named change its role and the explanation naming it", () => {
    const roles = eventRoles([
      saved("e1", [
        { source: "prompt", state: "cause", event_id: "p" },
        { source: "model", state: "not_it", event_id: "m" },
        { source: "kb", state: "not_connected", event_id: null },
      ]),
    ]);
    expect([...roles.keys()]).toEqual(["p", "m"]);
    expect(roles.get("p")).toEqual({
      state: "cause",
      word: "Cause",
      explanationId: "e1",
    });
    expect(roles.get("m").word).toBe("Not it");
  });

  it("keeps the strongest role, then the newest explanation", () => {
    const roles = eventRoles([
      saved("newest", [{ source: "model", state: "after", event_id: "m" }]),
      saved("middle", [{ source: "model", state: "partly", event_id: "m" }]),
      saved("oldest", [{ source: "model", state: "partly", event_id: "m" }]),
    ]);
    expect(roles.get("m")).toEqual({
      state: "partly",
      word: "Part cause",
      explanationId: "middle",
    });
  });

  it("names the cause and every measured part, not only each lane's row", () => {
    const second = `prompt:${OTHER_VERSION}:20261126T1200`;
    const together = "gateway:long-run-route:20261128T0920";
    const roles = eventRoles([
      explanation({
        result: {
          // The strip keeps one change a lane: the first prompt change.
          sources: [
            { source: "prompt", state: "partly", event_id: PROMPT_EVENT },
          ],
          cause_event_id: null,
          waterfall: [
            { kind: "anchor", label: "Before", value: 92 },
            { kind: "step", label: "v2.4", d: -20, event_id: PROMPT_EVENT },
            { kind: "step", label: "v2.5", d: -10, event_id: second },
            { kind: "joint", label: "Both", d: -1, event_ids: [together] },
            { kind: "step", label: "Unmeasured", d: null, event_id: "x:y:z" },
            { kind: "rest", label: "Not explained", d: 0, leads: null },
            { kind: "anchor", label: "After", value: 61 },
          ],
        },
      }),
    ]);
    expect(roles.get(second)).toEqual({
      state: "partly",
      word: "Part cause",
      explanationId: "e1",
    });
    expect(roles.get(together).word).toBe("Part cause");
    expect(roles.has("x:y:z")).toBe(false);
    // A snapshot with a cause its strip does not name.
    const partial = eventRoles([
      explanation({ result: { sources: [], cause_event_id: PROMPT_EVENT } }),
    ]);
    expect(partial.get(PROMPT_EVENT)).toEqual({
      state: "cause",
      word: "Cause",
      explanationId: "e1",
    });
  });

  it("finds the same change read over another window, seen at another minute", () => {
    const roles = eventRoles([explanation()]);
    // The snapshot named the version as seen at 22:10; the week's read saw
    // it first used at 23:00.
    const sameVersion = change(
      `prompt:${VERSION}:20261124T2300`,
      "2026-11-24T23:00:00Z",
    );
    expect(roleOf(roles, sameVersion)).toEqual({
      state: "cause",
      word: "Cause",
      explanationId: "e1",
    });
    expect(changeRow(sameVersion, roles, true)).toMatchObject({
      role: "Cause",
      lead: true,
      explanationId: "e1",
    });
  });

  it("gives a label moved onto the named version no role of its own", () => {
    const roles = eventRoles([explanation()]);
    // Inside the window, on the same version, but another change.
    const labelMove = change(
      "prompt:label-17:20261125T1000",
      "2026-11-25T10:00:00Z",
    );
    expect(roleOf(roles, labelMove)).toBeNull();
    expect(changeRow(labelMove, roles, true)).toMatchObject({
      role: NOT_EXPLAINED,
      explanationId: null,
    });
  });

  it("leaves a change unknown when the ids cannot tell it from a named one", () => {
    const roles = eventRoles([explanation()]);
    const unsure = change("prompt-version-24", "2026-11-25T10:00:00Z");
    expect(roleOf(roles, unsure)).toBe(UNKNOWN_ROLE);
    expect(changeRow(unsure, roles, true)).toMatchObject({
      role: "",
      lead: false,
      explanationId: null,
    });
    expect(unnamedChanges([unsure], roles, null)).toEqual([]);
    // After the window, or on another version, no explanation read it.
    expect(
      roleOf(roles, change("prompt-version-24", "2026-12-03T10:00:00Z")),
    ).toBeNull();
    expect(roleOf(roles, { ...unsure, ref: OTHER_VERSION })).toBeNull();
    // A snapshot that named the version under an id without its minute.
    const base = explanation();
    const older = eventRoles([
      explanation({
        result: {
          sources: [
            { source: "prompt", state: "cause", event_id: "prompt-v24" },
          ],
          cause_event_id: null,
          events: [{ ...base.result.events[0], id: "prompt-v24" }],
        },
      }),
    ]);
    expect(roleOf(older, change(PROMPT_EVENT, "2026-11-24T22:10:00Z"))).toBe(
      UNKNOWN_ROLE,
    );
  });

  it("ranks a change's own role with the same change's under other ids", () => {
    const base = explanation();
    const weekId = `prompt:${VERSION}:20261124T2300`;
    const week = change(weekId, "2026-11-24T23:00:00Z");
    // A newer explanation ruled the version out under the week's own id.
    const newer = (state) =>
      explanation({
        id: "e2",
        result: {
          sources: [{ source: "prompt", state, event_id: weekId }],
          cause_event_id: null,
          events: [{ ...base.result.events[0], id: weekId, at: week.at }],
        },
      });
    const roles = eventRoles([newer("not_it"), base]);
    expect(roles.get(weekId)).toMatchObject({ explanationId: "e2" });
    expect(roleOf(roles, week)).toEqual({
      state: "cause",
      word: "Cause",
      explanationId: "e1",
    });
    expect(changeRow(week, roles, true)).toMatchObject({
      role: "Cause",
      explanationId: "e1",
    });
    // Between equal roles, the newest explanation's.
    expect(roleOf(eventRoles([newer("cause"), base]), week)).toMatchObject({
      explanationId: "e2",
    });
    expect(roleOf(eventRoles([base, newer("cause")]), week)).toMatchObject({
      explanationId: "e1",
    });
  });

  it("matches over a window from its first instant up to, not at, its end", () => {
    const base = explanation();
    // A later explanation ruled the same version out over the days that
    // start where the first one's days end.
    const later = explanation({
      id: "e2",
      request: {
        ...base.request,
        window: {
          start: "2026-12-02T00:00:00+00:00",
          end: "2026-12-07T00:00:00+00:00",
        },
      },
      result: {
        sources: [
          { source: "prompt", state: "not_it", event_id: PROMPT_EVENT },
        ],
        cause_event_id: null,
      },
    });
    const roles = eventRoles([later, base]);
    const back = (minute, at) => change(`prompt:${VERSION}:${minute}`, at);
    expect(
      roleOf(roles, back("20261118T0000", "2026-11-18T00:00:00Z")),
    ).toMatchObject({ word: "Cause", explanationId: "e1" });
    expect(
      roleOf(roles, back("20261117T2359", "2026-11-17T23:59:00Z")),
    ).toBeNull();
    // The first window's end is the second's start: only the second reads it.
    expect(
      roleOf(roles, back("20261202T0000", "2026-12-02T00:00:00Z")),
    ).toMatchObject({ word: "Not it", explanationId: "e2" });
    // At the last window's end neither explanation read it.
    expect(
      roleOf(roles, back("20261207T0000", "2026-12-07T00:00:00Z")),
    ).toBeNull();
  });

  it("gives no role from a lane with no change, or not connected", () => {
    const roles = eventRoles([
      saved("e", [
        { source: "traffic", state: "no_change", event_id: "t" },
        { source: "kb", state: "not_connected", event_id: "k" },
      ]),
    ]);
    expect(roles.size).toBe(0);
  });

  it("reads nothing from snapshots without an id or sources", () => {
    expect(eventRoles([null, { result: {} }, saved("e", null)]).size).toBe(0);
    expect(eventRoles(undefined).size).toBe(0);
  });
});

describe("unnamedChanges", () => {
  const events = [
    event("old", "prompt", "2026-11-25T00:00:00Z"),
    event("named", "prompt", "2026-12-02T00:00:00Z"),
    event("kb", "kb", "2026-12-03T00:00:00Z"),
    event("no-time", "kb", null),
  ];
  const roles = new Map([["named", { state: "cause" }]]);

  it("keeps the changes since the start that nothing names", () => {
    expect(
      unnamedChanges(events, roles, "2026-11-30T11:00:00Z").map((e) => e.id),
    ).toEqual(["kb"]);
  });

  it("takes every dated change without a start", () => {
    expect(unnamedChanges(events, roles, null).map((e) => e.id)).toEqual([
      "old",
      "kb",
    ]);
    expect(unnamedChanges(null, roles, null)).toEqual([]);
  });
});

describe("changeRow", () => {
  const kb = event("kb:faq", "kb", "2026-12-03T09:00:00Z", "Shipping FAQ");

  it("names the change, its lane and its day", () => {
    expect(changeRow(kb, new Map(), true)).toEqual({
      id: "kb:faq",
      lane: "kb",
      label: "Shipping FAQ",
      laneLabel: "Knowledge base",
      day: "Dec 3",
      origin: "kb on spans",
      role: NOT_EXPLAINED,
      lead: false,
      explanationId: null,
    });
  });

  it("says Not explained only once every snapshot was read", () => {
    expect(changeRow(kb, new Map(), false).role).toBe("");
  });

  it("carries the role and the explanation that names it", () => {
    const roles = new Map([
      ["kb:faq", { state: "partly", word: "Part cause", explanationId: "e" }],
    ]);
    expect(changeRow(kb, roles, false)).toMatchObject({
      role: "Part cause",
      lead: true,
      explanationId: "e",
    });
  });

  it("falls back to the lane's name, with nothing made up", () => {
    expect(
      changeRow({ id: "x", kind: "model" }, new Map(), true),
    ).toMatchObject({ label: "Model & provider", day: "", origin: "" });
    expect(changeRow({ id: "y" }, new Map(), true)).toMatchObject({
      label: "Change",
      lane: "",
      laneLabel: "",
    });
  });
});

describe("cardDelta", () => {
  it("keeps small costs distinct at the same precision as the detail page", () => {
    const item = explanation({
      request: { metric: { type: "system_metric", id: "cost" } },
      result: {
        series: { unit: "USD", points: [] },
        change: { onset: { delta: 0.000002 }, segments: [{ mean: 0.000049 }] },
      },
    });
    expect(cardDelta(item)).toEqual({
      value: "$0.000051",
      change: "↑$0.000002",
      worse: true,
    });
  });

  it("gives the value after the change and the change, in points", () => {
    expect(cardDelta(explanation())).toEqual({
      value: "61%",
      change: "↓31",
      worse: true,
    });
  });

  it("uses the metric's unit for other numbers", () => {
    const latency = explanation({
      request: { metric: { type: "system_metric", id: "latency_p95" } },
      result: {
        series: { unit: "ms", points: [] },
        change: {
          onset: { t: "2026-11-24T22:00:00+00:00", delta: 120 },
          segments: [{ mean: 900 }],
          is_noise: false,
        },
      },
    });
    expect(cardDelta(latency)).toEqual({
      value: "1,020 ms",
      change: "↑120 ms",
      worse: true,
    });
  });

  it("reads the list row's metric when the snapshot has no request", () => {
    const { request, ...rest } = explanation();
    expect(request).toBeTruthy();
    const delta = cardDelta({
      ...rest,
      metric: { type: "system_metric", id: "error_rate" },
    });
    // The rate fell by 31: better for an error rate, so not coloured worse.
    expect(delta.worse).toBe(false);
  });

  it("is null when nothing moved, or for noise", () => {
    expect(cardDelta(explanation({ result: { change: null } }))).toBeNull();
    const base = explanation().result.change;
    expect(
      cardDelta(
        explanation({ result: { change: { ...base, is_noise: true } } }),
      ),
    ).toBeNull();
    expect(cardDelta(null)).toBeNull();
  });
});

describe("sparkModel", () => {
  it("scales the series into the box and starts the change before the onset", () => {
    const model = sparkModel(explanation().result);
    expect(model.points).toHaveLength(4);
    expect(model.points[0].y).toBe(0);
    expect(model.points[3].y).toBe(1);
    // The onset is Nov 24, 22:00: the stretch starts at the Nov 24 point.
    expect(model.from).toBe(1);
  });

  it("puts each daily point at its day's middle, and the onset in its day", () => {
    // Four days, Nov 23 to Nov 26: the box runs to the end of Nov 26.
    const model = sparkModel(explanation().result);
    expect(model.points.map((p) => p.x)).toEqual([0.125, 0.375, 0.625, 0.875]);
    // Nov 24, 22:00 is 46 of the box's 96 hours: inside Nov 24, after its
    // point and before Nov 25's.
    expect(model.onsetX).toBeCloseTo(46 / 96);
    expect(model.onsetX).toBeGreaterThan(model.points[1].x);
    expect(model.onsetX).toBeLessThan(model.points[2].x);
  });

  // The fixture's four days with the onset at `t`.
  const onsetAt = (t) => {
    const base = explanation().result;
    const change = { ...base.change, onset: { ...base.change.onset, t } };
    return sparkModel({ ...base, change });
  };

  it("starts the stretch at the point drawn before an onset early in a day", () => {
    // Nov 24, 06:00 is before Nov 24's point, drawn at its noon: the stretch
    // starts at Nov 23's, and the grey line stops before the mark.
    const model = onsetAt("2026-11-24T06:00:00+00:00");
    expect(model.from).toBe(0);
    expect(model.onsetX).toBeCloseTo(30 / 96);
    expect(model.onsetX).toBeGreaterThan(model.points[0].x);
    expect(model.onsetX).toBeLessThan(model.points[1].x);
  });

  it("starts the stretch at the point before a change found at a point's own time", () => {
    // A change point on daily points is the first day at the new level.
    const model = onsetAt("2026-11-25T00:00:00+00:00");
    expect(model.from).toBe(1);
    expect(model.onsetX).toBeCloseTo(48 / 96);
    expect(model.onsetX).toBeGreaterThan(model.points[1].x);
    expect(model.onsetX).toBeLessThan(model.points[2].x);
  });

  it("marks an onset on the last morning, inside the last stretch", () => {
    const model = onsetAt("2026-11-26T06:00:00+00:00");
    expect(model.from).toBe(2);
    expect(model.onsetX).toBeCloseTo(78 / 96);
    expect(model.onsetX).toBeGreaterThan(model.points[2].x);
    expect(model.onsetX).toBeLessThan(model.points[3].x);
  });

  it("has no stretch or mark for an onset after the last point", () => {
    // Late on the last day no point is drawn after it: nothing to colour.
    const late = ["2026-11-26T18:00:00+00:00", "2026-11-27T00:00:00+00:00"];
    for (const t of late) {
      const model = onsetAt(t);
      expect(model.from).toBeNull();
      expect(model.onsetX).toBeNull();
    }
    // Before the box, the whole line is the stretch, with no mark.
    const early = onsetAt("2026-11-22T23:00:00+00:00");
    expect(early.from).toBe(0);
    expect(early.onsetX).toBeNull();
  });

  it("spans hourly points from the first to the last", () => {
    const hour = (h, value) => ({
      t: `2026-11-24T${String(h).padStart(2, "0")}:00:00Z`,
      value,
    });
    const model = sparkModel({
      series: { points: [hour(20, 92), hour(21, 91), hour(23, 61)] },
      change: {
        onset: { t: "2026-11-24T22:00:00Z", delta: -31 },
        segments: [{ mean: 92 }],
        is_noise: false,
      },
    });
    expect(model.points.map((p) => p.x)).toEqual([0, 1 / 3, 1]);
    expect(model.onsetX).toBeCloseTo(2 / 3);
    expect(model.from).toBe(1);
  });

  it("keeps the hours of an hourly series with a point a day", () => {
    // A quiet topic read by the hour: one hour a day had sessions. Its
    // points do not start their days, so they are not taken for days.
    const model = sparkModel({
      series: {
        points: [
          { t: "2026-11-23T14:00:00Z", value: 92 },
          { t: "2026-11-24T14:00:00Z", value: 91 },
          { t: "2026-11-25T14:00:00Z", value: 61 },
        ],
      },
      change: {
        onset: { t: "2026-11-25T14:00:00Z", delta: -31 },
        segments: [{ mean: 92 }],
        is_noise: false,
      },
    });
    expect(model.points.map((p) => p.x)).toEqual([0, 0.5, 1]);
    // A change at a point's own time starts at the point before it.
    expect(model.from).toBe(1);
    expect(model.onsetX).toBe(1);
  });

  it("has no changed stretch when nothing moved", () => {
    const model = sparkModel(explanation({ result: { change: null } }).result);
    expect(model.from).toBeNull();
    expect(model.onsetX).toBeNull();
  });

  it("draws a flat series across the middle", () => {
    const model = sparkModel({
      series: {
        points: [
          { t: "2026-11-23T00:00:00Z", value: 5 },
          { t: "2026-11-24T00:00:00Z", value: 5 },
        ],
      },
    });
    expect(model.points.map((p) => p.y)).toEqual([0.5, 0.5]);
  });

  it("needs two points with a time and a value", () => {
    expect(sparkModel({ series: { points: [] } })).toBeNull();
    expect(
      sparkModel({
        series: {
          points: [
            { t: "2026-11-23T00:00:00Z", value: 5 },
            { t: "bad", value: 6 },
            { t: "2026-11-24T00:00:00Z", value: null },
          ],
        },
      }),
    ).toBeNull();
    expect(sparkModel(null)).toBeNull();
  });
});
