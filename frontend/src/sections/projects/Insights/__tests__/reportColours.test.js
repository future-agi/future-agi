import { createElement } from "react";
import PropTypes from "prop-types";
import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import {
  CATEGORY_PALETTE,
  HUB_CATEGORY_PALETTE,
  OTHER_COLOR,
  REST_ID,
  buildColorOrder,
  buildSegments,
  colorFor,
  railSegments,
  resultTops,
} from "../insightsDistribution";
import { useReportModel } from "../reportContext";

const run = (id, createdAt, tops) => ({
  id,
  created_at: createdAt,
  status: "completed",
  distribution: tops.map(([category_id, name, count]) => ({
    category_id,
    name,
    count,
    share: 0,
    status: "active",
  })),
});

// A run as the report page reads it, with its categories.
const opened = (summary) => ({
  id: summary.id,
  status: "completed",
  result: {
    categories: summary.distribution.map((d) => ({
      id: d.category_id,
      name: d.name,
      level: 1,
      parent_id: null,
      status: d.status,
      stats: { count: d.count },
    })),
  },
});

// The latest run ranks the categories the other way round from the oldest.
const oldest = run("r1", "2026-10-01T09:00:00Z", [
  ["refunds", "Refunds", 40],
  ["shipping", "Shipping", 25],
  ["sizing", "Sizing", 10],
]);
const latest = run("r2", "2026-10-08T09:00:00Z", [
  ["sizing", "Sizing", 45],
  ["shipping", "Shipping", 30],
  ["refunds", "Refunds", 5],
]);

// The report as the rail lists it (latest run only) and as its page reads
// it (every run, newest first).
const listed = (taxonomy) => ({
  id: "c1",
  name: "Topics",
  taxonomy,
  latest_run: latest,
});
const full = (taxonomy) => ({ ...listed(taxonomy), runs: [latest, oldest] });

// A rail card's legend shows six entries.
const CARD_ENTRIES = 6;

// The colour of each topic the card names; what it folds into Other is left
// out.
const railColours = (config, max) =>
  Object.fromEntries(
    railSegments(config, { max })
      .filter((s) => !s.muted)
      .map((s) => [s.id, s.color]),
  );

const reportColours = (config, open, ids) => {
  const { result } = renderHook(() => useReportModel(config, open));
  return Object.fromEntries(ids.map((id) => [id, result.current.colorOf(id)]));
};

describe("rail card and report colours", () => {
  it("match for a report with no saved categories", () => {
    const rail = railColours(listed({}));
    const ids = Object.keys(rail);
    expect(ids).toEqual(["sizing", "shipping", "refunds"]);
    expect(new Set(Object.values(rail)).size).toBe(3);
    expect(rail.sizing).toBe(CATEGORY_PALETTE.light[0]);
    const config = full({});
    // The latest run, and an older one opened from the trend, both agree.
    expect(reportColours(config, opened(latest), ids)).toEqual(rail);
    expect(reportColours(config, opened(oldest), ids)).toEqual(rail);
  });

  it("are unchanged for a report with saved categories", () => {
    const taxonomy = {
      tops: [
        { id: "refunds", name: "Refunds" },
        { id: "shipping", name: "Shipping" },
        { id: "sizing", name: "Sizing" },
      ],
    };
    const rail = railColours(listed(taxonomy));
    const ids = Object.keys(rail);
    const railBefore = buildColorOrder({ taxonomy, runs: [latest] });
    ids.forEach((id) => expect(rail[id]).toBe(colorFor(id, railBefore)));
    expect(rail).toEqual({
      refunds: CATEGORY_PALETTE.light[0],
      shipping: CATEGORY_PALETTE.light[1],
      sizing: CATEGORY_PALETTE.light[2],
    });

    const config = full(taxonomy);
    const open = opened(latest);
    const reportBefore = buildColorOrder({
      taxonomy,
      runs: config.runs,
      extra: resultTops(open.result.categories),
    });
    const report = reportColours(config, open, ids);
    ids.forEach((id) => expect(report[id]).toBe(colorFor(id, reportBefore)));
    expect(report).toEqual(rail);
  });

  // Seven topics as common as each other, listed G to A: more than the card
  // shows on its own.
  const tied = run(
    "r3",
    "2026-10-15T09:00:00Z",
    ["g", "f", "e", "d", "c", "b", "a"].map((id) => [id, id.toUpperCase(), 6]),
  );

  it.each([
    ["no saved categories", {}],
    [
      "saved categories",
      {
        tops: ["d", "a", "g", "b", "e", "c", "f"].map((id) => ({
          id,
          name: id.toUpperCase(),
        })),
      },
    ],
  ])("match when counts tie past the card's limit, with %s", (_, taxonomy) => {
    const card = { id: "c1", name: "Topics", taxonomy, latest_run: tied };
    const rail = railColours(card, CARD_ENTRIES);
    const ids = tied.distribution.map((d) => d.category_id);
    const report = reportColours(
      { ...card, runs: [tied, oldest] },
      opened(tied),
      ids,
    );
    // The report gives all seven a hue of their own, the two the card folds
    // into Other included...
    const hued = ids.filter((id) =>
      CATEGORY_PALETTE.light.includes(report[id]),
    );
    expect(hued).toEqual(ids);
    expect(new Set(hued.map((id) => report[id])).size).toBe(ids.length);
    // ...and every topic the card names has the report's colour.
    expect(Object.keys(rail)).toHaveLength(CARD_ENTRIES - 1);
    Object.entries(rail).forEach(([id, colour]) =>
      expect(report[id]).toBe(colour),
    );
  });

  it.each(["pending", "running", "failed"])(
    "keep the card's colours on any run opened while a newer run is %s",
    (status) => {
      // The card before the newer run started.
      const rail = railColours(listed({}));
      const ids = Object.keys(rail);
      const newer = {
        ...run("r3", "2026-10-15T09:00:00Z", [
          ["returns", "Returns", 70],
          ["refunds", "Refunds", 60],
        ]),
        status,
      };
      const config = {
        ...full({}),
        latest_run: newer,
        runs: [newer, latest, oldest],
      };
      expect(reportColours(config, opened(latest), ids)).toEqual(rail);
      expect(reportColours(config, opened(oldest), ids)).toEqual(rail);
    },
  );
});

describe("a report saved with more than eight categories", () => {
  // Thirteen saved categories, in their saved order. By size the bar names
  // two past the eighth slot (Login and password, Talk to a human) and folds
  // smaller ones that hold earlier slots into "5 more".
  const SAVED = [
    ["track", "Track an order", 260],
    ["refund", "Refund status", 70],
    ["return", "Return an item", 110],
    ["cancel", "Cancel subscription", 41],
    ["address", "Change delivery address", 19],
    ["payment", "Update payment method", 60],
    ["promo", "Promo code not working", 48],
    ["product", "Product questions", 120],
    ["login", "Login and password", 80],
    ["human", "Talk to a human", 52],
    ["warranty", "Warranty claim", 30],
    ["gift", "Gift cards", 35],
    ["shipping", "Shipping costs", 45],
  ];
  const summary = run("r9", "2026-12-13T09:00:00Z", SAVED);
  // 30 of the 1,000 matched no category.
  const latestRun = {
    ...summary,
    distribution: [
      ...summary.distribution,
      {
        category_id: "other",
        name: "Other",
        count: 30,
        share: 0,
        status: "unmatched",
      },
    ],
  };
  const config = {
    id: "c9",
    name: "What do customers need help with?",
    taxonomy: { tops: SAVED.map(([id, name]) => ({ id, name })) },
    latest_run: latestRun,
    runs: [latestRun],
  };
  const open = opened(latestRun);
  const HUB = { inHub: true, projectId: "p1", setProject: () => {} };
  const InHub = ({ children }) =>
    createElement(InsightsHubContext.Provider, { value: HUB }, children);
  InHub.propTypes = { children: PropTypes.node };
  // The model and the bar as the report page draws them, in the hub or not.
  const page = (hub) => {
    const { result } = renderHook(() => useReportModel(config, open), {
      wrapper: hub ? InHub : undefined,
    });
    const model = result.current;
    const bar = buildSegments(resultTops(model.categories), {
      order: model.order,
      mode: model.mode,
      foldBySize: hub,
    });
    return { model, bar };
  };
  const notMuted = (segments) => segments.filter((segment) => !segment.muted);

  it("gives each category the hub's bar names a hue of its own", () => {
    const { model, bar } = page(true);
    const named = notMuted(bar);
    expect(named.map((segment) => segment.id)).toEqual([
      "track",
      "product",
      "return",
      "login",
      "refund",
      "payment",
      "human",
      "promo",
    ]);
    const colours = named.map((segment) => segment.color);
    expect(new Set(colours).size).toBe(8);
    expect(colours).not.toContain(OTHER_COLOR.light);
    // The two past the eighth slot take the darker steps.
    expect(model.colorOf("login")).toBe(HUB_CATEGORY_PALETTE.light[8]);
    expect(model.colorOf("human")).toBe(HUB_CATEGORY_PALETTE.light[9]);
    // Grey is left to "5 more" and Other.
    const muted = bar.filter((segment) => segment.muted);
    expect(muted.map((segment) => segment.id)).toEqual([REST_ID, "other"]);
    muted.forEach((segment) => expect(segment.color).toBe(OTHER_COLOR.light));
    // The table, the findings and the rail card name each in the bar's hue.
    const card = railSegments(config, { max: CARD_ENTRIES, foldBySize: true });
    expect(notMuted(card).map((segment) => segment.id)).toContain("login");
    [...named, ...notMuted(card)].forEach((segment) =>
      expect(model.colorOf(segment.id)).toBe(segment.color),
    );
    // A category the bar folds keeps its own slot's hue.
    expect(model.colorOf("cancel")).toBe(CATEGORY_PALETTE.light[3]);
  });

  it("keeps the neutral mark past the eighth slot off the hub", () => {
    const { model } = page(false);
    expect(model.colorOf("login")).toBe(OTHER_COLOR.light);
    expect(model.colorOf("human")).toBe(OTHER_COLOR.light);
    expect(model.colorOf("track")).toBe(CATEGORY_PALETTE.light[0]);
    expect(model.colorOf("product")).toBe(CATEGORY_PALETTE.light[7]);
  });
});
