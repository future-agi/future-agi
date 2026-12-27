import { describe, expect, it } from "vitest";
import { hydrateStoredFilterList } from "src/api/contracts/filter-contract";
import {
  ITEM_KINDS,
  barAnswer,
  itemHref,
  itemsHref,
  openLinks,
} from "../scoreLinks";
import { items, label } from "./fixtures";

// A number opens the rows it counted: the link carries the same answer, time,
// source and person, and says whether traces, spans or sessions were scored.

const NOW = Date.parse("2026-12-10T12:00:00Z");
const RANGE = { from: "2026-11-01T00:00:00Z", to: "2026-12-01T00:00:00Z" };
const [traces, spans, sessions] = ITEM_KINDS;

const read = (href) => {
  const url = new URL(href, "http://app");
  const get = (key) => JSON.parse(url.searchParams.get(key));
  return {
    path: url.pathname,
    params: url.searchParams,
    filter: get("observeLinkFilter")?.[0],
    dates: (key) => get(key).dateFilter,
  };
};
const number = (op, value) => ({
  filter_type: "number",
  filter_op: op,
  filter_value: value,
});

describe("the answer behind a bar", () => {
  it("asks for the ratings nearest to a star", () => {
    expect(barAnswer("star", { lower: 2, upper: 2 })).toEqual([
      number("greater_than_or_equal", 1.5),
      number("less_than", 2.5),
    ]);
  });

  it("asks for a range that ends where the next begins", () => {
    const bar = { lower: 0.3, upper: 0.4 };
    expect(barAnswer("numeric", bar)).toEqual([
      number("greater_than_or_equal", 0.3),
      number("less_than", 0.4),
    ]);
    // The last bar holds the highest answer too.
    expect(barAnswer("numeric", { ...bar, isLast: true })[1]).toEqual(
      number("less_than_or_equal", 0.4),
    );
  });

  it("asks for a thumb or a category by name", () => {
    expect(barAnswer("thumbs_up_down", { value: "down" })).toEqual([
      { filter_type: "thumbs", filter_op: "equals", filter_value: "down" },
    ]);
    expect(barAnswer("categorical", { value: "Yes, partly" })).toEqual([
      {
        filter_type: "categorical",
        filter_op: "equals",
        filter_value: "Yes, partly",
      },
    ]);
  });
});

describe("the list behind a number", () => {
  it("opens the traces with one filter for one score", () => {
    const { path, params, filter, dates } = read(
      itemsHref(
        "p1",
        label("t"),
        traces,
        {
          ...RANGE,
          source: "end_user",
          answer: barAnswer("thumbs_up_down", { value: "down" }),
        },
        NOW,
      ),
    );
    expect(path).toBe("/dashboard/observe/p1/llm-tracing");
    expect(params.get("selectedTab")).toBe("trace");
    expect(filter).toEqual({
      column_id: "t",
      display_name: "Helpful",
      output_type: "thumbs_up_down",
      filter_config: {
        col_type: "ANNOTATION",
        filter_type: "score",
        filter_op: "equals",
        filter_value: {
          source_type: "trace",
          answer: [
            {
              filter_type: "thumbs",
              filter_op: "equals",
              filter_value: "down",
            },
          ],
          scored_from: RANGE.from,
          scored_to: RANGE.to,
          score_source: "end_user",
        },
      },
    });
    // The list's own range is when a trace ran: a year back, so that a trace
    // scored long after it is there, and up to the end of the scores.
    const [from, to] = dates("primaryTraceDateFilter").map((at) =>
      new Date(at.replace(" ", "T")).getTime(),
    );
    expect(to - Date.parse(RANGE.to)).toBe(1000);
    expect(Math.round((to - from) / 86400000)).toBe(365);
  });

  it("begins and ends at the very instant the server counted from and to", () => {
    // Of a score given very often only the latest count: from just after the
    // first one that was left out.
    const from = "2026-11-14T09:12:00.123457Z";
    const to = "2026-11-20T18:29:59.999999Z";
    const { filter } = read(
      itemsHref("p1", label("t"), traces, { from, to }, NOW),
    );
    expect(filter.filter_config.filter_value).toMatchObject({
      scored_from: from,
      scored_to: to,
    });
  });

  it.each([
    ["s", { lower: 2, upper: 2 }],
    ["a", { lower: 0.3, upper: 0.4, isLast: true }],
    ["t", { value: "down" }],
    ["c", { value: "Yes, partly" }],
    ["w", { value: "Too long" }],
  ])("survives the reading of the list as it was sent (%s)", (id, bar) => {
    const answer = barAnswer(label(id).type, bar);
    const { filter } = read(
      itemsHref("p1", label(id), traces, { ...RANGE, answer }, NOW),
    );
    expect(filter.filter_config.filter_value.answer).toEqual(answer);
    const sent = structuredClone(filter);
    expect(hydrateStoredFilterList([filter])).toEqual([sent]);
  });

  it.each([
    ["s", "number"],
    ["a", "number"],
    ["t", "thumbs"],
    ["c", "categorical"],
    ["w", "text"],
  ])(
    "asks for an answer that was counted where it names none (%s)",
    (id, type) => {
      const { filter } = read(itemsHref("p1", label(id), traces, RANGE, NOW));
      expect(filter.filter_config.filter_value.answer).toEqual([
        { filter_type: type, filter_op: "is_not_null" },
      ]);
      const sent = structuredClone(filter);
      expect(hydrateStoredFilterList([filter])).toEqual([sent]);
    },
  );

  it("opens spans and sessions in their own lists", () => {
    const span = read(itemsHref("p1", label("a"), spans, RANGE, NOW));
    expect(span.params.get("selectedTab")).toBe("spans");
    expect(span.filter.filter_config.filter_value.source_type).toBe(
      "observation_span",
    );
    expect(span.dates("primarySpanDateFilter")).toHaveLength(2);
    const session = read(itemsHref("p1", label("a"), sessions, RANGE, NOW));
    expect(session.path).toBe("/dashboard/observe/p1/sessions");
    expect(session.filter.filter_config.filter_value.source_type).toBe(
      "trace_session",
    );
    expect(session.dates("sessionDateFilter")).toHaveLength(2);
  });

  it("names the person, or that nobody is named", () => {
    const by = (person) =>
      read(itemsHref("p1", label("t"), traces, { ...RANGE, person }, NOW))
        .filter;
    expect(by({ id: "asha", name: "Asha Rao" }).display_name).toBe(
      "Helpful by Asha Rao",
    );
    expect(
      by({ id: "asha", name: "Asha Rao" }).filter_config.filter_value
        .annotator_id,
    ).toBe("asha");
    expect(
      by({ id: null, name: null }).filter_config.filter_value.annotator_id,
    ).toBeNull();
    expect(Object.keys(by(undefined).filter_config.filter_value)).not.toContain(
      "annotator_id",
    );
  });

  it("does not look beyond now", () => {
    const { dates } = read(
      itemsHref(
        "p1",
        label("t"),
        traces,
        { from: RANGE.from, to: "2026-12-31T00:00:00Z" },
        NOW,
      ),
    );
    expect(
      new Date(dates("primaryTraceDateFilter")[1].replace(" ", "T")).getTime(),
    ).toBe(NOW + 1000);
  });

  it("looks from the day the first of them began, where the server says so", () => {
    const { dates } = read(
      itemsHref(
        "p1",
        label("t"),
        traces,
        { ...RANGE, itemsFrom: new Date(2026, 9, 28, 15, 20).toISOString() },
        NOW,
      ),
    );
    expect(dates("primaryTraceDateFilter")[0]).toBe("2026-10-28 00:00:00");
  });

  it("lists the traces behind a written answer by its text", () => {
    expect(barAnswer("text", { value: "Too long" })).toEqual([
      { filter_type: "text", filter_op: "equals", filter_value: "Too long" },
    ]);
  });

  it("offers a list for each kind there is, counted as the server did", () => {
    const links = openLinks("p1", label("t"), items(271, 0, 1), RANGE, NOW);
    expect(links.map((link) => link.text)).toEqual(["271 traces", "1 session"]);
    // The list says how many the page counted.
    expect(links.map((link) => read(link.href).filter.display_name)).toEqual([
      "271 traces with Helpful",
      "1 session with Helpful",
    ]);
    expect(openLinks("p1", label("t"), items(), RANGE, NOW)).toEqual([]);
    expect(openLinks("p1", label("t"), undefined, RANGE, NOW)).toEqual([]);
  });
});

describe("one scored thing", () => {
  it("opens the trace, and the span in it", () => {
    expect(itemHref("p1", { source_type: "trace", trace_id: "t1" })).toBe(
      "/dashboard/observe/p1/trace/t1",
    );
    expect(
      itemHref("p1", {
        source_type: "observation_span",
        trace_id: "t1",
        span_id: "a/b",
      }),
    ).toBe("/dashboard/observe/p1/trace/t1?span_id=a%2Fb");
  });

  it("opens the traces of a session", () => {
    const { path, filter, dates } = read(
      itemHref(
        "p1",
        { source_type: "trace_session", session_id: "s1" },
        new Date(2026, 9, 28, 15, 20).toISOString(),
        NOW,
      ),
    );
    expect(dates("primaryTraceDateFilter")[0]).toBe("2026-10-28 00:00:00");
    expect(path).toBe("/dashboard/observe/p1/llm-tracing");
    expect(filter.column_id).toBe("session_id");
    expect(filter.filter_config.filter_value).toBe("s1");
  });

  it("has no link where nothing names it", () => {
    expect(itemHref("p1", { source_type: "trace", trace_id: null })).toBeNull();
    expect(
      itemHref("p1", { source_type: "trace_session", session_id: null }),
    ).toBeNull();
  });
});
