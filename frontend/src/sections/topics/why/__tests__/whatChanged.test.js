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
  cardTitle,
  changeRow,
  changesLine,
  daysLine,
  eventRoles,
  fetchRecentChanges,
  fetchRecentRead,
  looseChanges,
  movedCount,
  noEffectChanges,
  occurrenceOf,
  partialNote,
  partialParts,
  unreadNote,
  readRange,
  roleOf,
  sparkModel,
} from "../whatChanged";
import { deltaTip, questionOf, windowText } from "../whyApi";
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

describe("daysLine", () => {
  it("names the fourteen days with no count of their changes", () => {
    const days = allChangesWindow(Date.parse("2026-12-07T10:20:00Z"));
    expect(daysLine(days)).toBe("Last 14 days · Nov 24 – Dec 7");
    expect(daysLine(null)).toBe("Last 14 days");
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

describe("fetchRecentRead", () => {
  it("names the parts of a lane the read left unchecked", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          sources: [{ source: "model", state: "connected" }],
          events: [event("a", "model", "2026-11-25T00:00:00Z")],
          unchecked: ["speech"],
        },
      },
    });
    const read = await fetchRecentRead("p1", RANGE);
    expect(read.events.map((e) => e.id)).toEqual(["a"]);
    expect(read.partial).toEqual(["Speech"]);
    // The events alone read the same changes.
    await expect(fetchRecentChanges("p1", RANGE)).resolves.toHaveLength(1);
  });

  it("names none for an answer without the field or with unknown parts", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { events: [], unchecked: ["voice-mail"] } },
    });
    await expect(fetchRecentRead("p1", RANGE)).resolves.toEqual({
      events: [],
      partial: [],
      unread: [],
    });
    expect(partialParts({ events: [] })).toEqual([]);
    expect(partialParts(null)).toEqual([]);
  });

  it("names the lanes that could not be read, and lists no changes", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          sources: [
            { source: "prompt", state: "unavailable" },
            { source: "tool", state: "connected" },
          ],
          events: [event("a", "tool", "2026-11-25T00:00:00Z")],
          unchecked: [],
        },
      },
    });
    await expect(fetchRecentRead("p1", RANGE)).resolves.toEqual({
      events: null,
      partial: [],
      unread: ["Prompt"],
    });
  });
});

describe("unreadNote", () => {
  it("names the lanes of the two weeks that could not be read", () => {
    expect(unreadNote(["Prompt"])).toBe(
      "Prompt changes of the last 14 days could not be read",
    );
    // The whole read failed.
    expect(unreadNote([])).toBe(
      "Changes of the last 14 days could not be read",
    );
  });
});

describe("partialNote", () => {
  it("says which changes were not checked and why", () => {
    expect(partialNote(["Speech"])).toBe(
      "Speech changes not checked: too much data",
    );
    expect(partialNote([])).toBeNull();
    expect(partialNote(undefined)).toBeNull();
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

  describe("when a number is asked about again", () => {
    const ID = "model:mini:20261215T1800";
    const landed = event(ID, "model", "2026-12-15T18:00:00Z");
    // A run that found the drop of `day` in one topic's error share.
    const asked = (id, state, day = "17", topic = "t1") => ({
      id,
      status: "completed",
      request: {
        metric: { type: "topic_measure", id: "error_share", topic_id: topic },
        window: { start: "2026-12-10T00:00:00Z", end: "2026-12-24T00:00:00Z" },
      },
      result: {
        change: { onset: { t: `2026-12-${day}T00:00:00Z` } },
        sources: [{ source: "model", state, event_id: ID }],
      },
    });
    const said = (...runs) => {
      const role = roleOf(eventRoles(runs), landed);
      return [role.state, role.explanationId];
    };

    it("takes back what the earlier run ruled out", () => {
      const roles = eventRoles([
        asked("later", "not_tested"),
        asked("earlier", "not_it"),
      ]);
      expect(roles.get(ID)).toMatchObject({ explanationId: "later" });
      expect(noEffectChanges([landed], roles, null)).toEqual([]);
      expect(looseChanges([landed], roles, null)).toEqual([landed]);
      expect(changeRow(landed, roles, true).role).toBe("Possible");
    });

    it("rules a change out once the newest run does", () => {
      const runs = [asked("later", "not_it"), asked("earlier", "not_tested")];
      expect(said(...runs)).toEqual(["not_it", "later"]);
      expect(noEffectChanges([landed], eventRoles(runs), null)).toEqual([
        landed,
      ]);
    });

    it("rules a change out only when each number's newest run does", () => {
      const other = asked("other", "not_tested", "17", "t2");
      expect(said(asked("later", "not_it"), other)).toEqual([
        "not_tested",
        "other",
      ]);
      // Another move of the same number is a card of its own too.
      const move = asked("move", "not_tested", "12");
      expect(said(asked("later", "not_it"), move)).toEqual([
        "not_tested",
        "move",
      ]);
      expect(
        said(asked("later", "not_it"), asked("other", "not_it", "17", "t2")),
      ).toEqual(["not_it", "later"]);
    });

    it("keeps a cause its card still names", () => {
      expect(
        said(asked("later", "not_tested"), asked("earlier", "cause")),
      ).toEqual(["cause", "earlier"]);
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
    expect(looseChanges([unsure], roles, null)).toEqual([]);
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

  it("names a release folded into the named change with its role, in its lane", () => {
    const base = explanation();
    // The explainer folded the release into the prompt version it names.
    const release = {
      kind: "agent",
      id: "agent:Prompt v2.4:4be1c0d2:20261124T2159",
      label: "Prompt v2.4",
      at: "2026-11-24T21:59:00+00:00",
    };
    const [prompt, ...rest] = base.result.events;
    const roles = eventRoles([
      explanation({ result: { events: [{ ...prompt, release }, ...rest] } }),
    ]);
    expect(roles.get(release.id)).toEqual({
      state: "cause",
      word: "Cause",
      explanationId: "e1",
      lane: "prompt",
    });
    // The week's read finds no prompt version to fold it into, so it lists
    // the release on its own: it is the cause, not a change nothing named.
    const listed = {
      id: release.id,
      kind: "agent",
      at: release.at,
      label: "Prompt v2.4",
      origin: "from release markers",
      ref: "4be1c0d2-0000-4000-8000-000000000001",
    };
    expect(changeRow(listed, roles, true)).toMatchObject({
      lane: "prompt",
      laneLabel: "Prompts",
      label: "Prompt v2.4",
      role: "Cause",
      lead: true,
      explanationId: "e1",
    });
    expect(looseChanges([listed], roles, null)).toEqual([]);
    // Read over another window, seen at another minute: the same release.
    const again = {
      ...listed,
      id: "agent:Prompt v2.4:4be1c0d2:20261125T0000",
      at: "2026-11-25T00:00:00+00:00",
    };
    expect(changeRow(again, roles, true)).toMatchObject({ role: "Cause" });
    // A snapshot that folded nothing names no release.
    expect(eventRoles([base]).has(release.id)).toBe(false);
  });

  it("names a release an older snapshot saved beside the named change, as the explainer's page reads it", () => {
    const base = explanation();
    // Saved before the explainer folded releases: the release marker is an
    // event of its own, with the version's name, a minute before it.
    const release = {
      id: "agent:Prompt v2.4:4be1c0d2:20261124T2209",
      kind: "agent",
      at: "2026-11-24T22:09:00+00:00",
      label: "Prompt  v2.4",
      ramp: null,
      origin: "from release markers",
      ref: "4be1c0d2-0000-4000-8000-000000000001",
      diff: null,
    };
    const older = explanation({
      result: { events: [...base.result.events, release] },
    });
    const roles = eventRoles([older]);
    expect(roles.get(release.id)).toEqual({
      state: "cause",
      word: "Cause",
      explanationId: "e1",
      lane: "prompt",
    });
    const listed = { ...release, at: "2026-11-24T22:09:00Z" };
    expect(changeRow(listed, roles, true)).toMatchObject({
      lane: "prompt",
      role: "Cause",
      lead: true,
    });
    expect(looseChanges([listed], roles, null)).toEqual([]);
    // Another name, more than a day away, or not from release markers: a
    // change of its own, which nothing named.
    const apart = [
      { ...release, id: "agent:v1.4.2:1:20261124T2209", label: "v1.4.2" },
      {
        ...release,
        id: "agent:Prompt v2.4:1:20261126T0000",
        at: "2026-11-26T00:00:00+00:00",
      },
      { ...release, id: "agent:Prompt v2.4:2:20261124T2209", origin: "" },
    ];
    const none = eventRoles([
      explanation({ result: { events: [...base.result.events, ...apart] } }),
    ]);
    apart.forEach((other) => expect(none.has(other.id)).toBe(false));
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

describe("looseChanges", () => {
  const events = [
    event("old", "prompt", "2026-11-25T00:00:00Z"),
    event("named", "prompt", "2026-12-02T00:00:00Z"),
    event("kb", "kb", "2026-12-03T00:00:00Z"),
    event("no-time", "kb", null),
  ];
  const roles = new Map([["named", { state: "cause" }]]);

  it("keeps the changes since the start that nothing names", () => {
    expect(
      looseChanges(events, roles, "2026-11-30T11:00:00Z").map((e) => e.id),
    ).toEqual(["kb"]);
  });

  it("keeps the ones an explanation names as no cause of its number", () => {
    const states = { after: "after", "not-tested": "not_tested" };
    const shown = { cause: "cause", part: "partly", "ruled-out": "not_it" };
    const all = { ...states, ...shown };
    const listed = Object.keys(all).map((id) =>
      event(id, "model", "2026-12-02T00:00:00Z"),
    );
    const found = new Map(
      Object.entries(all).map(([id, state]) => [id, { state }]),
    );
    expect(looseChanges(listed, found, null).map((e) => e.id)).toEqual(
      Object.keys(states),
    );
  });

  it("takes every dated change without a start", () => {
    expect(looseChanges(events, roles, null).map((e) => e.id)).toEqual([
      "old",
      "kb",
    ]);
    expect(looseChanges(null, roles, null)).toEqual([]);
  });
});

describe("No effect found, and the count line", () => {
  const events = [
    event("cause", "prompt", "2026-12-02T00:00:00Z"),
    event("part", "model", "2026-12-02T01:00:00Z"),
    event("ruled-out", "kb", "2026-12-03T00:00:00Z", "Shipping FAQ"),
    event("old-ruled-out", "kb", "2026-11-25T00:00:00Z"),
    event("unnamed", "tool", "2026-12-03T02:00:00Z"),
  ];
  // The model is ruled out by one explanation and a part by another: it
  // keeps the stronger role.
  const roles = eventRoles([
    saved("e1", [
      { source: "prompt", state: "cause", event_id: "cause" },
      { source: "model", state: "not_it", event_id: "part" },
      { source: "kb", state: "not_it", event_id: "ruled-out" },
      { source: "kb", state: "not_it", event_id: "old-ruled-out" },
    ]),
    saved("e2", [{ source: "model", state: "partly", event_id: "part" }]),
  ]);

  it("files only the week's changes every explanation ruled out", () => {
    expect(
      noEffectChanges(events, roles, "2026-11-30T00:00:00Z").map((e) => e.id),
    ).toEqual(["ruled-out"]);
    expect(noEffectChanges(null, roles, null)).toEqual([]);
  });

  it("counts the changes named as a cause or a part, once all are read", () => {
    expect(movedCount(events, roles, true)).toBe(2);
    expect(movedCount(events, roles, false)).toBeNull();
  });

  // The server's test_the_badge_counts_the_changes_the_page_counts reads the
  // same runs and changes.
  it("counts the changes the server's changes summary counts", () => {
    const run = (id, from, to, result) => ({
      id,
      status: "completed",
      request: {
        metric: { type: "system_metric", id },
        window: { start: `2026-12-${from}`, end: `2026-12-${to}` },
      },
      result,
    });
    const found = eventRoles([
      run("error_rate", "08T00:00:00Z", "15T00:00:00Z", {
        cause_event_id: "prompt:v24:20261212T0900",
        sources: [
          {
            source: "model",
            state: "partly",
            event_id: "model:mini:20261212T0800",
          },
          { source: "kb", state: "not_it", event_id: "kb:faq:20261212T1100" },
          {
            source: "eval",
            state: "not_tested",
            event_id: "eval:tone:20261212T1200",
          },
        ],
      }),
      run("latency_p95", "08T00:00:00Z", "15T00:00:00Z", {
        sources: [],
        waterfall: [
          {
            kind: "joint",
            d: 300,
            event_ids: [
              "tool:search:20261213T0100",
              "gateway:eu:20261213T0130",
            ],
          },
        ],
      }),
      // Read other days than the ones the change it names landed in.
      run("cost", "01T00:00:00Z", "05T00:00:00Z", {
        cause_event_id: "model:large:20261202T0000",
      }),
    ]);
    const at = {
      "prompt:v24:20261212T0900": "12T09:00:00Z",
      "model:mini:20261212T1000": "12T10:00:00Z",
      "kb:faq:20261212T1100": "12T11:00:00Z",
      "eval:tone:20261212T1200": "12T12:00:00Z",
      "tool:search:20261213T0100": "13T01:00:00Z",
      "model:large:20261220T0000": "20T00:00:00Z",
      "agent:unasked:20261214T0000": "14T00:00:00Z",
    };
    const listed = Object.entries(at).map(([id, time]) =>
      event(id, id.split(":")[0], `2026-12-${time}`),
    );
    expect(movedCount(listed, found, true)).toBe(3);
  });

  it("reads as the design's line over the same days as All changes", () => {
    expect(changesLine(events, RANGE, 2)).toEqual({
      count: "5 changes",
      tail: ` · ${windowText(RANGE)} · 2 moved a number`,
    });
    expect(changesLine([events[0]], RANGE, null)).toEqual({
      count: "1 change",
      tail: ` · ${windowText(RANGE)}`,
    });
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
      when: "Dec 3, 09:00 UTC",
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

  it("calls a change the explanations ruled out what its group calls it", () => {
    const roles = new Map([
      ["kb:faq", { state: "not_it", word: "Not it", explanationId: "e" }],
    ]);
    expect(changeRow(kb, roles, true)).toMatchObject({
      role: "No effect found",
      lead: false,
    });
    // Only while the week's No effect found group lists it: from before
    // the week, it names its lane alone.
    expect(changeRow(kb, roles, true, "2026-12-03T00:00:00Z").role).toBe(
      "No effect found",
    );
    expect(changeRow(kb, roles, true, "2026-12-04T00:00:00Z")).toMatchObject({
      role: "",
      laneLabel: "Knowledge base",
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

describe("cardTitle", () => {
  it("names the number its page asks about, starting with a capital", () => {
    expect(cardTitle(explanation())).toBe("Task completion");
    // A list row, before its snapshot is read.
    expect(
      cardTitle({
        metric: { type: "system_metric", id: "error_rate" },
        label: "error rate",
      }),
    ).toBe("Error rate");
    // A topic's own measure is named by its topic.
    expect(
      cardTitle({
        request: {
          metric: {
            type: "topic_measure",
            id: "resolution_rate",
            name: "Refund status",
          },
        },
      }),
    ).toBe("Refund status");
  });

  it("says This number when nothing names it", () => {
    expect(cardTitle({ id: "x" })).toBe("This number");
    expect(cardTitle(null)).toBe("This number");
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

  it("writes a rate's points as its levels read, as the explainer's title", () => {
    // 92.1% to 60.6%: "61%" and "↓31", not the "↓32" of the 31.5 between.
    const base = explanation().result;
    const half = explanation({
      result: {
        change: {
          ...base.change,
          onset: { ...base.change.onset, delta: -31.5 },
          segments: [
            { ...base.change.segments[0], mean: 92.1 },
            ...base.change.segments.slice(1),
          ],
        },
      },
    });
    expect(cardDelta(half)).toMatchObject({ value: "61%", change: "↓31" });
    // 75.16% to 70.03% is written "75.2%" and "70.0%".
    const small = explanation({
      result: {
        change: {
          ...base.change,
          onset: { ...base.change.onset, delta: -5.13 },
          segments: [
            { ...base.change.segments[0], mean: 75.16 },
            ...base.change.segments.slice(1),
          ],
        },
      },
    });
    expect(cardDelta(small)).toMatchObject({ value: "70.0%", change: "↓5.2" });
    expect(deltaTip(small)).toMatch(/^75\.2% → 70\.0% · /);
    expect(questionOf(small)).toMatch(/ from 75\.2% to 70\.0%\?$/);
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

  it("gives a topic's cost no colour, as nothing tested its change", () => {
    const stretch = (unit) =>
      cardDelta(
        explanation({
          request: {
            metric: {
              type: "topic_measure",
              id: "cost_per_session",
              higher_is_better: false,
            },
          },
          result: {
            series: { unit, points: [] },
            change: {
              onset: { t: "2026-11-24T22:00:00+00:00", delta: 5 },
              segments: [
                { mean: 10, n: 40 },
                { mean: 15, n: 40 },
              ],
              is_noise: false,
            },
          },
        }),
      ).worse;
    expect(stretch("USD")).toBeNull();
    // A rate's was tested.
    expect(stretch("%")).toBe(true);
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
  it("scales the series into the box and starts the change where the day before it ends", () => {
    const model = sparkModel(explanation().result);
    // Four days, each drawn from its start to its end.
    expect(model.points).toHaveLength(8);
    expect(model.points[0].y).toBe(0);
    expect(model.points[7].y).toBe(1);
    // The onset is Nov 24, 22:00: the change shows from Nov 25, so the
    // stretch starts where Nov 24 ends.
    expect(model.from).toBe(3);
  });

  it("leaves a rate's day of a few sessions a gap, not a swing", () => {
    const day = (d, value, n) => ({
      t: `2026-11-${d}T00:00:00+00:00`,
      value,
      n,
    });
    const points = [
      day("21", 60, 40),
      day("22", 100, 1),
      day("23", 40, 30),
      day("24", 0, 2),
    ];
    const line = (unit) =>
      sparkModel({ series: { unit, points } }).points.map((p) => p.y);
    // Nov 24, the last day, is left off: the line ends with Nov 23.
    expect(line("%")).toEqual([0, 0, null, null, 1, 1]);
    // A cost of one call is that day's cost.
    expect(line("USD")).toHaveLength(8);
    // With hardly a day left, every day is drawn.
    const few = points.map((p) => ({ ...p, n: 1 }));
    expect(
      sparkModel({ series: { unit: "%", points: few } }).points,
    ).toHaveLength(8);
  });

  it("draws each day flat across it, the onset on the midnight its after days start", () => {
    // Four days, Nov 23 to Nov 26: the box runs to the end of Nov 26.
    const model = sparkModel(explanation().result);
    expect(model.points.map((p) => p.x)).toEqual([
      0, 0.25, 0.25, 0.5, 0.5, 0.75, 0.75, 1,
    ]);
    expect(model.points[2].y).toBe(model.points[3].y);
    // Nov 25 starts 48 of the box's 96 hours in: the step from Nov 24's
    // level to Nov 25's and the mark meet there.
    expect(model.onsetX).toBeCloseTo(48 / 96);
    const [end, start] = model.points.slice(model.from, model.from + 2);
    expect(end.x).toBeCloseTo(model.onsetX);
    expect(start.x).toBeCloseTo(model.onsetX);
    expect(start.y).toBeGreaterThan(end.y);
  });

  // The fixture's four days with the onset at `t` and the after side from
  // `start`, as the run split them; with no `start`, a snapshot that does
  // not say where its after side starts.
  const onsetAt = (t, start = null) => {
    const base = explanation().result;
    const [beforeSide, afterSide] = base.change.segments;
    const after = start ? { ...afterSide, start } : { mean: afterSide.mean };
    const change = {
      ...base.change,
      onset: { ...base.change.onset, t },
      segments: [beforeSide, after],
    };
    return sparkModel({ ...base, change });
  };

  it("shows a change from the day the run's after side starts", () => {
    // Early or late on Nov 24, the first day after it is Nov 25.
    const inside = ["2026-11-24T06:00:00+00:00", "2026-11-24T22:00:00+00:00"];
    for (const t of inside) {
      const model = onsetAt(t, "2026-11-25T00:00:00+00:00");
      expect(model.from).toBe(3);
      expect(model.onsetX).toBeCloseTo(48 / 96);
    }
    // An after side that starts inside a day starts its days at the next
    // midnight, as Compare names them.
    const hourly = onsetAt(
      "2026-11-24T22:00:00+00:00",
      "2026-11-24T22:00:00+00:00",
    );
    expect(hourly.onsetX).toBeCloseTo(48 / 96);
  });

  it("shows a change from the midnight nearest it when the snapshot does not say", () => {
    // Late on Nov 24 or early on Nov 25: Nov 25, the first day mostly at
    // the new level, where the line steps.
    const near = ["2026-11-24T22:00:00+00:00", "2026-11-25T06:00:00+00:00"];
    for (const t of near) {
      const model = onsetAt(t);
      expect(model.from).toBe(3);
      expect(model.onsetX).toBeCloseTo(48 / 96);
    }
    // Early on Nov 24: Nov 24, where the day before it ends.
    const early = onsetAt("2026-11-24T06:00:00+00:00");
    expect(early.from).toBe(1);
    expect(early.onsetX).toBeCloseTo(24 / 96);
  });

  it("starts the stretch where the day before ends for a change found at a day's start", () => {
    // A change point on daily points is the first day at the new level.
    const model = onsetAt(
      "2026-11-25T00:00:00+00:00",
      "2026-11-25T00:00:00+00:00",
    );
    expect(model.from).toBe(3);
    expect(model.onsetX).toBeCloseTo(48 / 96);
    // On the last day, the stretch is that day's step.
    const last = onsetAt(
      "2026-11-26T00:00:00+00:00",
      "2026-11-26T00:00:00+00:00",
    );
    expect(last.from).toBe(5);
    expect(last.onsetX).toBeCloseTo(72 / 96);
  });

  it("has no stretch or mark for an onset no day starts after", () => {
    // Late in the last day, or at its end, no day is drawn after it.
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

  it("breaks the line over a day with no point, and starts the stretch after it", () => {
    // A comparison around a release early on Nov 25 leaves that day out;
    // its after side starts on Nov 26.
    const base = explanation().result;
    const model = sparkModel({
      ...base,
      series: {
        unit: "%",
        points: base.series.points.filter(
          (point) => !point.t.startsWith("2026-11-25"),
        ),
      },
      change: {
        ...base.change,
        onset: { ...base.change.onset, t: "2026-11-25T06:00:00+00:00" },
        segments: [
          base.change.segments[0],
          { ...base.change.segments[1], start: "2026-11-26T00:00:00+00:00" },
        ],
      },
    });
    // Four days in the box, the one left out with no value.
    expect(model.points.map((p) => p.x)).toEqual([
      0, 0.25, 0.25, 0.5, 0.5, 0.75, 0.75, 1,
    ]);
    expect(model.points.map((p) => p.y === null)).toEqual([
      false,
      false,
      false,
      false,
      true,
      true,
      false,
      false,
    ]);
    // The stretch starts on Nov 26, at the mark, not across the gap.
    expect(model.from).toBe(6);
    expect(model.onsetX).toBeCloseTo(72 / 96);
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

  it("starts an hourly stretch after the onset when data is missing before it", () => {
    // Read hourly, with nothing for days before the onset: the change is
    // coloured from the first hour after it, never back across the gap.
    const hour = (day, h, value) => ({
      t: `2026-12-${day}T${String(h).padStart(2, "0")}:00:00Z`,
      value,
    });
    const model = sparkModel({
      series: {
        points: [
          hour(10, 1, 2900),
          hour(10, 2, 2950),
          hour(16, 3, 3800),
          hour(16, 4, 3850),
        ],
      },
      change: {
        onset: { t: "2026-12-16T02:00:00Z", delta: 880 },
        segments: [{ mean: 2960 }],
        is_noise: false,
      },
    });
    // The line breaks over the missing days (a vertex with no value), so
    // nothing slopes across them; the stretch starts at Dec 16, 03:00.
    expect(model.points.map((p) => p.y === null)).toEqual([
      false,
      false,
      true,
      false,
      false,
    ]);
    expect(model.from).toBe(3);
    expect(model.points[model.from].x).toBeGreaterThanOrEqual(model.onsetX);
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
    // Two days, each from its start to its end.
    expect(model.points.map((p) => p.y)).toEqual([0.5, 0.5, 0.5, 0.5]);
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
