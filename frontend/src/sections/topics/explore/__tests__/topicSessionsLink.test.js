import { describe, expect, it } from "vitest";
import {
  readTopicFilter,
  readTopicSlice,
  sliceChips,
  topicListName,
  topicParam,
  topicSessionsLink,
  topicSliceParam,
  valueSlice,
  withTopicSlice,
  withoutTopicFilter,
} from "../topicSessionsLink";

const TID = "8f3a51c2-0000-4000-8000-000000000001";

describe("topicSessionsLink", () => {
  it("opens Sessions filtered to the topic, with its name and the way back", () => {
    const link = topicSessionsLink({
      projectId: "p1",
      unit: "sessions",
      lens: "want",
      topicId: TID,
      name: "Refund status",
      back: "/dashboard/insights/p1/topics/want/x?start=a",
    });
    const url = new URL(link, "https://x.invalid");
    expect(url.pathname).toBe("/dashboard/observe/p1/sessions");
    expect(url.searchParams.get("tab")).toBe("sessions");
    expect(url.searchParams.get("topic")).toBe(`want:${TID}`);
    expect(url.searchParams.get("topicName")).toBe("Refund status");
    expect(url.searchParams.get("topicBack")).toBe(
      "/dashboard/insights/p1/topics/want/x?start=a",
    );
  });

  it("opens the list on the page's period, not on the list's own week", () => {
    const range = {
      start: "2026-11-27T18:00:00.000Z",
      end: "2026-12-27T18:00:00.000Z",
    };
    const datesOf = (unit, name) => {
      const link = topicSessionsLink({
        projectId: "p1",
        unit,
        lens: "want",
        topicId: TID,
        range,
      });
      const url = new URL(link, "https://x.invalid");
      return JSON.parse(url.searchParams.get(name));
    };
    for (const dates of [
      datesOf("sessions", "sessionDateFilter"),
      datesOf("traces", "primaryTraceDateFilter"),
    ]) {
      expect(dates.dateOption).toBe("Custom");
      // The list reads them in the browser's own time.
      expect(dates.dateFilter.map((d) => new Date(d).toISOString())).toEqual([
        range.start,
        range.end,
      ]);
    }
  });

  it("opens the Trace list for a project read by traces or calls", () => {
    const link = topicSessionsLink({
      projectId: "p1",
      unit: "traces",
      lens: "short",
      topicId: TID,
    });
    const url = new URL(link, "https://x.invalid");
    expect(url.pathname).toBe("/dashboard/observe/p1/llm-tracing");
    expect(url.searchParams.get("tab")).toBe("traces");
    expect(url.searchParams.get("selectedTab")).toBe("trace");
    expect(topicListName("traces")).toBe("Trace");
    expect(topicListName("sessions")).toBe("Sessions");
  });

  it("sends no link for an id the list can't read, nor a way back outside", () => {
    expect(topicParam("want", "t1")).toBeNull();
    expect(
      topicSessionsLink({ projectId: "p1", lens: "want", topicId: "t1" }),
    ).toBeNull();
    const link = topicSessionsLink({
      projectId: "p1",
      lens: "want",
      topicId: TID,
      back: "https://evil.example/",
    });
    expect(
      new URL(link, "https://x.invalid").searchParams.has("topicBack"),
    ).toBe(false);
  });

  it("reads the filter back, and the address without it", () => {
    const search = `?tab=sessions&topic=want:${TID}&topicName=Refund&topicBack=%2F%2Fevil`;
    expect(readTopicFilter(search)).toEqual({
      param: `want:${TID}`,
      lens: "want",
      topicId: TID,
      name: "Refund",
      back: null,
    });
    expect(readTopicFilter("?topic=want:nope")).toBeNull();
    expect(withoutTopicFilter(search)).toBe("?tab=sessions");
  });
});

describe("a slice of the topic", () => {
  const slice = {
    outcome: "unresolved",
    signal: "reasked",
    attrs: { prompt_version: "v2.4" },
  };

  it("rides after the topic, and reads back with its chips", () => {
    const link = topicSessionsLink({
      projectId: "p1",
      lens: "want",
      topicId: TID,
      name: "Refund status",
      slice,
    });
    const param = new URL(link, "https://x.invalid").searchParams.get("topic");
    expect(param).toBe(
      `want:${TID};outcome=unresolved;signal=reasked;attr.prompt_version=v2.4`,
    );
    const filter = readTopicFilter(`?topic=${encodeURIComponent(param)}`);
    expect(filter.topicId).toBe(TID);
    expect(filter.slice).toEqual(slice);
    expect(sliceChips(filter.slice).map((chip) => chip.label)).toEqual([
      "Ended as = Unresolved",
      "Users did: Re-asked",
      "Prompt version is v2.4",
    ]);
  });

  it("opens the sessions that logged an error, with their chip", () => {
    const param = topicSliceParam("short", TID, { errors: true });
    expect(param).toBe(`short:${TID};errors=yes`);
    const search = `?topic=${encodeURIComponent(param)}`;
    const filter = readTopicFilter(search);
    expect(filter.slice).toEqual({ errors: true });
    const [chip] = sliceChips(filter.slice);
    expect(chip.label).toBe("Logged an error");
    expect(readTopicFilter(withTopicSlice(search, chip.rest)).slice).toBe(
      undefined,
    );
    expect(readTopicSlice(`short:${TID};errors=no`)).toBeNull();
  });

  it("leaves out what the list can't take", () => {
    expect(
      topicSliceParam("want", TID, {
        outcome: "sideways",
        signal: "x",
        attrs: { a__in: "1", model: "a;b", plan: "x".repeat(65) },
      }),
    ).toBe(`want:${TID}`);
    // A part that would make the parameter too long for the list.
    const long = topicSliceParam("want", TID, {
      outcome: "unresolved",
      attrs: { a: "x".repeat(60), b: "y".repeat(60) },
    });
    expect(long.length).toBeLessThanOrEqual(128);
    expect(long).toContain(";outcome=unresolved");
  });

  it("drops one part with its chip's ×, keeping the topic and the rest", () => {
    const param = topicSliceParam("want", TID, slice);
    const search = `?tab=sessions&topic=${encodeURIComponent(param)}`;
    const [outcome] = sliceChips(readTopicFilter(search).slice);
    const next = withTopicSlice(search, outcome.rest);
    expect(readTopicFilter(next).slice).toEqual({
      signal: "reasked",
      attrs: { prompt_version: "v2.4" },
    });
    expect(new URLSearchParams(next).get("tab")).toBe("sessions");
  });

  it("makes a slice of one text value of an attribute or System field only", () => {
    expect(valueSlice("prompt_version", "v2.4", "system")).toEqual({
      attrs: { prompt_version: "v2.4" },
    });
    expect(valueSlice("plan", "free", "attribute")).toEqual({
      attrs: { plan: "free" },
    });
    expect(valueSlice("eval:x", "Passed", "eval")).toBeNull();
    expect(valueSlice("plan", "__other__", "attribute")).toBeNull();
    expect(valueSlice("plan", "true", "attribute")).toBeNull();
    expect(valueSlice("plan", 3, "attribute")).toBeNull();
    expect(valueSlice(TID, "x", "attribute")).toBeNull();
  });
});
