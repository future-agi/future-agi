import { describe, expect, it } from "vitest";
import {
  decomposeColor,
  getContrastRatio,
  getLuminance,
} from "@mui/material/styles";
import { dsPalette } from "src/theme/ds-tokens";
import {
  CATEGORY_COLORS,
  CATEGORY_COLORS_DARK,
  EXTENDED_CATEGORY_COLORS,
  HUB_CATEGORY_COLORS,
} from "src/sections/projects/LLMTracing/InstantEval/results/answerColors";
import {
  CATEGORY_PALETTE,
  HUB_CATEGORY_PALETTE,
  OTHER_COLOR,
  OTHER_ID,
  REST_ID,
  TREND_REST_NAME,
  buildAreaSeries,
  buildCategoryTree,
  buildColorOrder,
  buildSegments,
  buildTrend,
  categoriesFor,
  colorFor,
  isMutedCategory,
  mergeEchoedSubcategories,
  railSegments,
  reportColorOrder,
  resultTops,
  runTops,
  sortCategoryTree,
} from "../insightsDistribution";
import runFixture from "./fixtures/run_sessions_failures.json";

const categories = runFixture.result.result.categories;

const run = (id, createdAt, distribution, extra = {}) => ({
  id,
  created_at: createdAt,
  status: "completed",
  distribution: distribution.map(([category_id, name, count]) => ({
    category_id,
    name,
    count,
    share: 0,
    status: name === "Other" ? "unmatched" : "active",
  })),
  ...extra,
});

describe("buildColorOrder", () => {
  it("puts the saved categories first and skips muted ones", () => {
    const order = buildColorOrder({
      taxonomy: {
        tops: [
          { id: "b", name: "Beta" },
          { id: "o", name: "Other" },
        ],
      },
      runs: [run("r1", "2026-10-01", [["a", "Alpha", 10]])],
    });
    expect(order).toEqual(["b", "a"]);
  });

  it("keeps a category's colour across runs whatever its rank", () => {
    const runs = [
      run("r2", "2026-10-02", [
        ["y", "Y", 50],
        ["x", "X", 5],
      ]),
      run("r1", "2026-10-01", [
        ["x", "X", 30],
        ["y", "Y", 10],
      ]),
    ];
    const order = buildColorOrder({ runs });
    expect(order).toEqual(["x", "y"]);
    expect(colorFor("x", order, "light")).toBe(CATEGORY_PALETTE.light[0]);
    expect(colorFor("x", order, "dark")).toBe(CATEGORY_PALETTE.dark[0]);
  });

  it("uses the category hues, each mode's own step, in slot order", () => {
    const light = [1, 2, 4, 6].map((i) => dsPalette("light").data[i]);
    const dark = [1, 2, 4, 6].map((i) => dsPalette("dark").data[i]);
    // Blue, teal, pink and lime first: no red beside the high-severity mark.
    expect(CATEGORY_PALETTE.light.slice(0, 4)).toEqual([
      "#2563EB",
      "#0D9488",
      "#DB2777",
      "#65A30D",
    ]);
    expect(CATEGORY_PALETTE.light).not.toContain(
      dsPalette("light").status.danger.solid,
    );
    // The guide's red, which dataBrand still carries.
    expect(CATEGORY_PALETTE.light).not.toContain(
      dsPalette("light").dataBrand[2],
    );
    expect(CATEGORY_PALETTE.dark.slice(0, 4)).toEqual(dark);
    const order = ["a", "b", "c", "d"];
    order.forEach((id, slot) => {
      expect(colorFor(id, order, "light")).toBe(light[slot]);
      expect(colorFor(id, order, "dark")).toBe(dark[slot]);
    });
    expect(colorFor("a", order, "dark")).not.toBe(
      colorFor("a", order, "light"),
    );
    const [segment] = buildSegments([{ id: "a", name: "A", count: 3 }], {
      order,
      mode: "dark",
    });
    expect(segment.color).toBe(dark[0]);
  });

  it("gives slots five to eight a lighter step of the four hues, and no ninth", () => {
    const order = Array.from({ length: 9 }, (_, i) => `c${i}`);
    ["light", "dark"].forEach((mode) => {
      const hues = CATEGORY_PALETTE[mode];
      expect(hues).toHaveLength(8);
      expect(hues).toEqual(EXTENDED_CATEGORY_COLORS[mode]);
      // The first four are Instant eval's own; Ask keeps those four.
      expect(hues.slice(0, 4)).toEqual(
        mode === "dark" ? CATEGORY_COLORS_DARK : CATEGORY_COLORS,
      );
      // Eight hues told apart, none of them the grey Other keeps.
      expect(new Set(hues).size).toBe(8);
      expect(hues).not.toContain(OTHER_COLOR[mode]);
      expect(hues).not.toContain(dsPalette(mode).status.danger.solid);
      hues.forEach((hue, slot) => {
        expect(colorFor(`c${slot}`, order, mode)).toBe(hue);
      });
      expect(colorFor("c8", order, mode)).toBeNull();
    });
    expect(colorFor("c4", order)).toBe(CATEGORY_PALETTE.light[4]);
    expect(colorFor("c7", order)).toBe(CATEGORY_PALETTE.light[7]);
  });
});

describe("the hub's twelve hues", () => {
  const order = Array.from({ length: 13 }, (_, i) => `c${i}`);

  it("keeps the eight, then a darker step of the four, and no thirteenth", () => {
    ["light", "dark"].forEach((mode) => {
      const hues = HUB_CATEGORY_PALETTE[mode];
      expect(hues).toEqual(HUB_CATEGORY_COLORS[mode]);
      expect(hues).toHaveLength(12);
      expect(hues.slice(0, 8)).toEqual(CATEGORY_PALETTE[mode]);
      expect(new Set(hues).size).toBe(12);
      expect(hues).not.toContain(OTHER_COLOR[mode]);
      hues.forEach((hue, slot) => {
        expect(colorFor(`c${slot}`, order, mode, { hub: true })).toBe(hue);
      });
      expect(colorFor("c12", order, mode, { hub: true })).toBeNull();
      // Off the hub a ninth slot is still the neutral mark's.
      expect(colorFor("c8", order, mode)).toBeNull();
    });
  });

  it("keeps each darker step on its hue, clear of status, Yes and No", () => {
    ["light", "dark"].forEach((mode) => {
      const ds = dsPalette(mode);
      const four = mode === "dark" ? CATEGORY_COLORS_DARK : CATEGORY_COLORS;
      const taken = [
        ds.status.danger.solid,
        ds.status.danger.fg,
        ds.status.success.solid,
        ds.status.warning.solid,
        ds.dataBrand[0],
        ds.dataBrand[3],
      ];
      HUB_CATEGORY_PALETTE[mode].slice(8).forEach((color, slot) => {
        expect(hueGap(color, four[slot])).toBeLessThanOrEqual(2);
        expect(getLuminance(color)).toBeLessThan(getLuminance(four[slot]));
        taken.forEach((other) =>
          expect(hueGap(color, other)).toBeGreaterThanOrEqual(25),
        );
        // Text on it reads with one of the two inks.
        expect(
          Math.max(
            getContrastRatio(color, ds.text.primary),
            getContrastRatio(color, ds.background.paper),
          ),
        ).toBeGreaterThanOrEqual(4.5);
      });
    });
  });
});

describe("reportColorOrder", () => {
  const oldest = run("r1", "2026-10-01", [
    ["x", "X", 30],
    ["y", "Y", 10],
    ["o", "Other", 4],
  ]);
  const latest = run("r2", "2026-10-02", [
    ["y", "Y", 50],
    ["x", "X", 5],
    ["w", "W", 5],
  ]);
  // A list item knows only the latest run; the full report has them all.
  const listItem = { id: "c1", taxonomy: {}, latest_run: latest };
  const detail = { ...listItem, runs: [latest, oldest] };

  it("puts the latest run's categories first when none are saved", () => {
    // Largest first; W and X tie, so W comes first by name.
    expect(reportColorOrder(listItem)).toEqual(["y", "w", "x"]);
    expect(reportColorOrder(detail)).toEqual(["y", "w", "x"]);
    expect(reportColorOrder(undefined)).toEqual([]);
  });

  it("then adds what only other runs or the open run have", () => {
    const older = run("r0", "2026-09-30", [["v", "V", 9]]);
    expect(
      reportColorOrder(
        { ...detail, runs: [latest, oldest, older] },
        { extra: [{ id: "u", name: "U", count: 1 }] },
      ),
    ).toEqual(["y", "w", "x", "v", "u"]);
  });

  it.each(["pending", "running", "failed"])(
    "keeps the latest completed run first while a newer run is %s",
    (status) => {
      // The newer run has counts: a category of its own, and X, both larger
      // than anything completed.
      const newer = run(
        "r3",
        "2026-10-03",
        [
          ["p", "P", 90],
          ["x", "X", 80],
        ],
        { status },
      );
      const config = {
        ...detail,
        latest_run: newer,
        runs: [newer, latest, oldest],
      };
      expect(reportColorOrder(config)).toEqual(["y", "w", "x"]);
      expect(reportColorOrder(config)).toEqual(reportColorOrder(detail));
    },
  );

  it("gives saved categories their saved slots, and otherwise counts completed runs only", () => {
    // A failed run between the two completed ones, with counts.
    const failed = run(
      "r1b",
      "2026-10-01T12:00:00Z",
      [
        ["q", "Q", 70],
        ["y", "Y", 60],
      ],
      { status: "failed" },
    );
    const runs = [latest, failed, oldest];
    expect(reportColorOrder({ ...detail, runs })).toEqual(["y", "w", "x"]);
    const taxonomy = {
      tops: [
        { id: "w", name: "W" },
        { id: "x", name: "X" },
      ],
    };
    expect(reportColorOrder({ ...detail, taxonomy, runs }).slice(0, 2)).toEqual(
      ["w", "x"],
    );
  });

  it("breaks count ties by name, in the latest run and in older ones", () => {
    const newest = run("r3", "2026-10-03", [
      ["z", "Zed", 5],
      ["a", "Ant", 5],
    ]);
    const middle = run("r2", "2026-10-02", [
      ["n", "Newt", 4],
      ["m", "Moth", 4],
    ]);
    const first = run("r1", "2026-10-01", [
      ["y", "Yak", 3],
      ["b", "Bee", 3],
    ]);
    // The latest run leads; what only older runs have follows, oldest first.
    expect(
      reportColorOrder({
        taxonomy: {},
        latest_run: newest,
        runs: [newest, middle, first],
      }),
    ).toEqual(["a", "z", "b", "y", "m", "n"]);
  });

  it("keeps the order of a report with saved categories as it was", () => {
    const taxonomy = {
      tops: [
        { id: "x", name: "X" },
        { id: "t", name: "T" },
      ],
    };
    const extra = [{ id: "u", name: "U", count: 1 }];
    const frozen = { ...detail, taxonomy };
    expect(reportColorOrder(frozen, { extra })).toEqual(
      buildColorOrder({ taxonomy, runs: frozen.runs, extra }),
    );
    expect(reportColorOrder(frozen, { extra })).toEqual([
      "x",
      "t",
      "y",
      "w",
      "u",
    ]);
    expect(reportColorOrder({ ...listItem, taxonomy })).toEqual(
      buildColorOrder({ taxonomy, runs: [latest] }),
    );
  });
});

describe("railSegments", () => {
  it("draws the latest completed run in the report's slots", () => {
    const latest = run("r2", "2026-10-02", [
      ["x", "X", 5],
      ["y", "Y", 50],
    ]);
    const segments = railSegments(
      { taxonomy: {}, latest_run: latest },
      { mode: "dark" },
    );
    expect(segments.map((s) => [s.id, s.color])).toEqual([
      ["y", CATEGORY_PALETTE.dark[0]],
      ["x", CATEGORY_PALETTE.dark[1]],
    ]);
  });

  it("draws nothing until the latest run is complete", () => {
    // Each unfinished run has counts, so only its status keeps the bar empty.
    ["pending", "running", "failed"].forEach((status) => {
      const unfinished = run(
        "r3",
        "2026-10-03",
        [
          ["y", "Y", 50],
          ["x", "X", 5],
        ],
        { status },
      );
      expect(railSegments({ taxonomy: {}, latest_run: unfinished })).toEqual(
        [],
      );
    });
    expect(railSegments({ latest_run: null })).toEqual([]);
  });

  it.each([
    ["no saved categories", undefined, ["a", "b", "c", "d", "e"]],
    [
      "saved categories",
      ["d", "a", "g", "b", "e", "c", "f"],
      ["d", "a", "g", "b", "e"],
    ],
  ])(
    "shows the topics the report colours first when counts tie, with %s",
    (_, saved, shown) => {
      // Seven topics as common as each other, listed G to A, on a card
      // legend of six entries.
      const tied = run(
        "r1",
        "2026-10-01",
        ["g", "f", "e", "d", "c", "b", "a"].map((id) => [
          id,
          id.toUpperCase(),
          5,
        ]),
      );
      const config = {
        taxonomy: saved
          ? { tops: saved.map((id) => ({ id, name: id.toUpperCase() })) }
          : {},
        latest_run: tied,
      };
      const segments = railSegments(config, { max: 6 });
      expect(reportColorOrder(config).slice(0, 5)).toEqual(shown);
      expect(segments.map((s) => s.id)).toEqual([...shown, OTHER_ID]);
      segments.slice(0, 4).forEach((segment, slot) => {
        expect(segment.color).toBe(CATEGORY_PALETTE.light[slot]);
      });
      expect(segments.at(-1).members).toHaveLength(2);
    },
  );
});

describe("buildSegments", () => {
  const items = [
    { id: "a", name: "A", count: 40 },
    { id: "b", name: "B", count: 30 },
    { id: "c", name: "C", count: 20 },
    { id: "d", name: "D", count: 5 },
    { id: "u", name: "Other", count: 5, status: "unmatched" },
  ];
  const order = ["a", "b", "c", "d"];

  it("orders by size, greys the unmatched bucket and sums to one", () => {
    const segments = buildSegments(items, { order });
    expect(segments.map((s) => s.id)).toEqual(["a", "b", "c", "d", "u"]);
    // The fourth category takes the fourth hue.
    expect(segments[3]).toMatchObject({
      id: "d",
      name: "D",
      color: CATEGORY_PALETTE.light[3],
      count: 5,
    });
    expect(segments.at(-1)).toMatchObject({
      name: "Other",
      color: OTHER_COLOR.light,
      count: 5,
      muted: true,
    });
    expect(segments.at(-1).members.map((member) => member.id)).toEqual(["u"]);
    expect(segments.reduce((sum, segment) => sum + segment.count, 0)).toBe(100);
    expect(items.map((item) => item.id)).toEqual(["a", "b", "c", "d", "u"]);
    expect(segments.reduce((sum, s) => sum + s.share, 0)).toBeCloseTo(1);
  });

  it("folds the tail into Other when capped for a card legend", () => {
    const segments = buildSegments(items, { order, max: 3 });
    expect(segments.map((s) => s.name)).toEqual(["A", "B", "Other"]);
    expect(segments[2]).toMatchObject({ id: OTHER_ID, count: 30 });
  });

  it("draws a run with nothing to fold the same when folded by size", () => {
    expect(buildSegments(items, { order, foldBySize: true })).toEqual(
      buildSegments(items, { order }),
    );
  });

  it("keeps the unmatched bucket apart from the folded tail when capped by size", () => {
    // Three segments in all: Other takes one, "N more" another.
    const segments = buildSegments(items, { order, max: 3, foldBySize: true });
    expect(segments.map((s) => s.name)).toEqual(["A", "3 more", "Other"]);
    expect(segments[1]).toMatchObject({ id: REST_ID, count: 55, muted: true });
    expect(segments[1].members.map((member) => member.id)).toEqual([
      "b",
      "c",
      "d",
    ]);
    expect(segments[2]).toMatchObject({ id: "u", count: 5, muted: true });
  });
});

describe("buildSegments folded by size, as the Insights hub draws a run", () => {
  // A report's saved categories in slot order, and a run of 1,000 in which
  // Login and password (8%), Talk to a human and Shipping costs (5% each)
  // sit past the eighth slot while smaller ones hold slots before it.
  const saved = [
    ["track", "Track an order", 260],
    ["refund", "Refund status", 70],
    ["return", "Return an item", 110],
    ["cancel", "Cancel subscription", 40],
    ["product", "Product questions", 120],
    ["payment", "Update payment method", 60],
    ["promo", "Promo code not working", 50],
    ["address", "Change delivery address", 20],
    ["login", "Login and password", 80],
    ["human", "Talk to a human", 50],
    ["shipping", "Shipping costs", 50],
    ["gift", "Gift cards", 35],
    ["warranty", "Warranty", 25],
  ];
  const order = saved.map(([id]) => id);
  // 30 of the 1,000 matched no category.
  const latest = run("r1", "2026-12-13", [...saved, ["other", "Other", 30]]);
  const items = runTops(latest);
  const ids = (segments) => segments.map((segment) => segment.id);

  it("still folds by slot without the option, as outside the hub", () => {
    // The default: larger categories past the eighth slot fold into Other,
    // which reads 27% rather than the 3% that matched nothing.
    const segments = buildSegments(items, { order });
    expect(ids(segments)).not.toContain("login");
    expect(ids(segments)).toContain("address");
    expect(segments.at(-1)).toMatchObject({
      id: OTHER_ID,
      name: "Other",
      count: 270,
    });
  });

  it("names the largest categories, whatever their slot", () => {
    const segments = buildSegments(items, { order, foldBySize: true });
    expect(ids(segments)).toEqual([
      "track",
      "product",
      "return",
      "login",
      "refund",
      "payment",
      "promo",
      "human",
      REST_ID,
      "other",
    ]);
    const byId = (id) => segments.find((segment) => segment.id === id);
    const login = byId("login");
    // Past the eighth slot (its slot is the ninth): a darker step of the
    // first hue, not the grey of "N more" and Other, and a category to open.
    expect(login).toMatchObject({
      name: "Login and password",
      count: 80,
      color: HUB_CATEGORY_PALETTE.light[8],
    });
    expect(login.muted).toBeUndefined();
    expect(login.share).toBeCloseTo(0.08);
    expect(byId("human").color).toBe(HUB_CATEGORY_PALETTE.light[9]);
    expect(byId("track").color).toBe(CATEGORY_PALETTE.light[0]);
    expect(byId("refund").color).toBe(CATEGORY_PALETTE.light[1]);
    // Slots five to eight keep a hue of their own.
    expect(byId("product").color).toBe(CATEGORY_PALETTE.light[4]);
    expect(byId("promo").color).toBe(CATEGORY_PALETTE.light[6]);
  });

  it.each([
    ["the report's bar", undefined],
    ["a rail card", 6],
  ])(
    "gives every category %s names a hue of its own, grey left to N more and Other",
    (_, max) => {
      ["light", "dark"].forEach((mode) => {
        const segments = buildSegments(items, {
          order,
          mode,
          max,
          foldBySize: true,
        });
        const named = segments.filter((segment) => !segment.muted);
        const muted = segments.filter((segment) => segment.muted);
        const colours = named.map((segment) => segment.color);
        expect(named.length).toBeGreaterThanOrEqual(4);
        expect(new Set(colours).size).toBe(named.length);
        expect(colours).not.toContain(OTHER_COLOR[mode]);
        colours.forEach((colour) =>
          expect(HUB_CATEGORY_PALETTE[mode]).toContain(colour),
        );
        expect(muted.map((segment) => segment.id)).toEqual([REST_ID, "other"]);
        muted.forEach((segment) =>
          expect(segment.color).toBe(OTHER_COLOR[mode]),
        );
      });
    },
  );

  it("folds the smaller ones into N more and keeps Other for what matched nothing", () => {
    const segments = buildSegments(items, { order, foldBySize: true });
    const rest = segments.find((segment) => segment.id === REST_ID);
    expect(rest).toMatchObject({
      name: "5 more",
      count: 170,
      muted: true,
      color: OTHER_COLOR.light,
    });
    expect(rest.members.map((member) => member.id)).toEqual([
      "shipping",
      "cancel",
      "gift",
      "warranty",
      "address",
    ]);
    expect(rest.share).toBeCloseTo(0.17);
    expect(segments.at(-1)).toMatchObject({
      id: "other",
      name: "Other",
      count: 30,
      muted: true,
    });
    expect(segments.at(-1).share).toBeCloseTo(0.03);
    const others = segments.filter((segment) => segment.name === "Other");
    expect(others).toHaveLength(1);
    const sum = (key) => segments.reduce((total, s) => total + s[key], 0);
    expect(sum("count")).toBe(1000);
    expect(sum("share")).toBeCloseTo(1);
  });

  it("keeps a capped card to max segments, Other included", () => {
    const segments = buildSegments(items, { order, max: 6, foldBySize: true });
    expect(segments.map((segment) => segment.name)).toEqual([
      "Track an order",
      "Product questions",
      "Return an item",
      "Login and password",
      "9 more",
      "Other",
    ]);
    expect(segments[4]).toMatchObject({ id: REST_ID, count: 400 });
    expect(segments[5]).toMatchObject({ id: "other", count: 30 });
  });

  it("passes the fold on for a rail card", () => {
    const config = {
      taxonomy: { tops: saved.map(([id, name]) => ({ id, name })) },
      latest_run: latest,
    };
    expect(railSegments(config, { max: 6, foldBySize: true })).toEqual(
      buildSegments(items, { order, max: 6, foldBySize: true }),
    );
    expect(railSegments(config, { max: 6 })).toEqual(
      buildSegments(items, { order, max: 6 }),
    );
  });

  it("names a lone smaller category rather than calling it 1 more", () => {
    const nine = Array.from({ length: 9 }, (_, i) => ({
      id: `c${i}`,
      name: `C${i}`,
      count: 90 - i * 10,
    }));
    const segments = buildSegments(nine, {
      order: nine.map((item) => item.id),
      foldBySize: true,
    });
    expect(ids(segments)).toEqual(nine.map((item) => item.id));
    expect(ids(segments)).not.toContain(REST_ID);
  });
});

describe("buildAreaSeries with the rest folded apart, as the Insights hub draws a trend", () => {
  // Two runs of ten categories each, and what matched none: the trend names
  // eight, so two of each run are left over.
  const ten = (scale) =>
    Array.from({ length: 10 }, (_, i) => [`c${i}`, `C${i}`, scale(i)]);
  const runs = [
    run("r2", "2026-10-02", [...ten(() => 10), ["u", "Other", 20]]),
    run("r1", "2026-10-01", [...ten((i) => 20 - i), ["u", "Other", 5]]),
  ];
  const order = Array.from({ length: 10 }, (_, i) => `c${i}`);
  const ids = (series) => series.map((entry) => entry.id);

  it("still folds the rest into Other without the option, as outside the hub", () => {
    const { series, rows } = buildAreaSeries(runs, { order });
    expect(ids(series)).toEqual([...order.slice(0, 8), OTHER_ID]);
    // C8 and C9 merge with what matched nothing.
    expect(rows.map((row) => row.counts[OTHER_ID])).toEqual([28, 40]);
    expect(rows[0].counts).not.toHaveProperty(REST_ID);
  });

  it("keeps the categories it doesn't name apart from Other", () => {
    const { series, rows } = buildAreaSeries(runs, { order, foldRest: true });
    expect(ids(series)).toEqual([...order.slice(0, 8), REST_ID, OTHER_ID]);
    expect(series.at(-2)).toEqual({
      id: REST_ID,
      name: TREND_REST_NAME,
      color: OTHER_COLOR.light,
      muted: true,
    });
    expect(series.at(-1)).toMatchObject({
      id: OTHER_ID,
      name: "Other",
      muted: true,
    });
    // Oldest first: C8 and C9 (12 and 11, then 10 each) are the rest; Other
    // is only what matched no category.
    expect(rows.map((row) => row.counts[REST_ID])).toEqual([23, 20]);
    expect(rows.map((row) => row.counts[OTHER_ID])).toEqual([5, 20]);
    expect(rows[0].shares[REST_ID]).toBeCloseTo(23 / 160);
    expect(rows[0].shares[OTHER_ID]).toBeCloseTo(5 / 160);
    rows.forEach((row) => {
      const sum = Object.values(row.shares).reduce((a, b) => a + b, 0);
      expect(sum).toBeCloseTo(1);
    });
  });

  it("gives each of the eight named categories a hue of its own", () => {
    const { series } = buildAreaSeries(runs, { order, foldRest: true });
    series.slice(0, 8).forEach((entry, slot) => {
      expect(entry.color).toBe(CATEGORY_PALETTE.light[slot]);
    });
  });

  it("draws the same series when every category is named", () => {
    const few = [
      run("r2", "2026-10-02", [
        ["a", "A", 6],
        ["b", "B", 2],
        ["o", "Other", 2],
      ]),
      run("r1", "2026-10-01", [
        ["a", "A", 3],
        ["b", "B", 1],
      ]),
    ];
    const pair = ["a", "b"];
    const folded = buildAreaSeries(few, { order: pair, foldRest: true });
    expect(folded).toEqual(buildAreaSeries(few, { order: pair }));
  });
});

describe("buildTrend", () => {
  it("lists completed runs oldest first", () => {
    const rows = buildTrend(
      [
        run("new", "2026-10-03", [["a", "A", 6]]),
        run("failed", "2026-10-02", [["a", "A", 6]], { status: "failed" }),
        run("old", "2026-10-01", [["a", "A", 3]], { analysed_count: 3 }),
      ],
      { order: ["a"] },
    );
    expect(rows.map((r) => r.runId)).toEqual(["old", "new"]);
    expect(rows[0].count).toBe(3);
    expect(rows[1].segments[0].color).toBe(CATEGORY_PALETTE.light[0]);
  });
});

describe("category tree", () => {
  it("nests subcategories under their top", () => {
    const tree = buildCategoryTree(categories);
    expect(tree).toHaveLength(3);
    const unresponsive = tree.find((row) => row.id === "3ffe0720fc9b");
    expect(unresponsive.expandable).toBe(true);
    expect(unresponsive.childRows.map((c) => c.id)).toEqual([
      "21d2b5dfc84e",
      "b84f080935f0",
      "dbabb1b07db7",
      "2d6dede91fc9",
    ]);
  });

  it("reads a top with one identical child as a single level", () => {
    const tree = buildCategoryTree([
      {
        id: "t",
        level: 1,
        has_children: true,
        children: ["s"],
        stats: { count: 4 },
      },
      { id: "s", level: 2, parent_id: "t", stats: { count: 4 } },
    ]);
    expect(tree[0].expandable).toBe(false);
  });

  it("keeps a lone sub that names a real theme under a generic top", () => {
    const tree = buildCategoryTree([
      {
        id: "t",
        name: "Emerging",
        level: 1,
        has_children: true,
        children: ["s"],
        stats: { count: 4 },
      },
      {
        id: "s",
        name: "Refund loops",
        level: 2,
        parent_id: "t",
        stats: { count: 4 },
      },
    ]);
    expect(tree[0].expandable).toBe(true);
    expect(tree[0].childRows.map((c) => c.name)).toEqual(["Refund loops"]);
  });

  it("sorts by any column and keeps the unmatched bucket last", () => {
    const tree = buildCategoryTree([
      ...categories,
      {
        id: "unmatched-top",
        name: "Other",
        level: 1,
        status: "unmatched",
        stats: { count: 99, users: 99 },
      },
    ]);
    const byCount = sortCategoryTree(tree, "count", "desc");
    expect(byCount.at(-1).id).toBe("unmatched-top");
    expect(byCount[0].id).toBe("a55e9078defc");
    const byUsers = sortCategoryTree(tree, "users", "asc");
    expect(byUsers[0].stats.users).toBeLessThanOrEqual(byUsers[1].stats.users);
    expect(isMutedCategory(byUsers.at(-1))).toBe(true);
  });

  it("reads top-level items off a result", () => {
    expect(resultTops(categories).map((t) => t.count)).toEqual([28, 18, 26]);
  });
});

describe("a sub named like its only top", () => {
  const top = (id, name, children, extra = {}) => ({
    id,
    name,
    level: 1,
    parent_id: null,
    children,
    has_children: Boolean(children?.length),
    stats: { count: 6 },
    ...extra,
  });
  const sub = (id, name, parentId, extra = {}) => ({
    id,
    name,
    level: 2,
    parent_id: parentId,
    stats: { count: 6 },
    ...extra,
  });

  it("folds the sub into its top, whatever its case or spacing", () => {
    const { categories: merged, echoes } = mergeEchoedSubcategories([
      top("t1", "Refunds", ["s1"], { description: "" }),
      sub("s1", "  refunds ", "t1", {
        description: "Asked for money back",
        insight: { root_cause: "Slow refunds" },
      }),
    ]);
    expect(merged).toEqual([
      expect.objectContaining({
        id: "t1",
        name: "Refunds",
        level: 1,
        children: [],
        has_children: false,
        description: "Asked for money back",
        insight: { root_cause: "Slow refunds" },
      }),
    ]);
    expect([...echoes]).toEqual([["s1", "t1"]]);
    const [row] = buildCategoryTree(merged);
    expect(row).toMatchObject({ id: "t1", childRows: [], expandable: false });
  });

  it("finds the sub by parent when the top lists no children", () => {
    const { categories: merged, echoes } = mergeEchoedSubcategories([
      top("t1", "Refunds", undefined),
      sub("s1", "Refunds", "t1"),
    ]);
    expect(merged.map((c) => c.id)).toEqual(["t1"]);
    expect(echoes.get("s1")).toBe("t1");
  });

  it("keeps a top's own description and notes", () => {
    const { categories: merged } = mergeEchoedSubcategories([
      top("t1", "Refunds", ["s1"], {
        description: "Top",
        notable: [{ kind: "failure" }],
      }),
      sub("s1", "Refunds", "t1", { description: "Sub", notable: [] }),
    ]);
    expect(merged[0]).toMatchObject({
      description: "Top",
      notable: [{ kind: "failure" }],
    });
  });

  it("leaves a top with one differently named sub as it is", () => {
    const input = [
      top("t1", "Billing", ["s1"]),
      sub("s1", "Card declined", "t1"),
    ];
    const { categories: merged, echoes } = mergeEchoedSubcategories(input);
    expect(merged).toBe(input);
    expect(echoes.size).toBe(0);
  });

  it("leaves a top with two subs, even when one shares its name", () => {
    const input = [
      top("t1", "Refunds", ["s1", "s2"]),
      sub("s1", "Refunds", "t1", { stats: { count: 4 } }),
      sub("s2", "Partial refunds", "t1", { stats: { count: 2 } }),
    ];
    expect(mergeEchoedSubcategories(input).categories).toBe(input);
  });

  it("names each category once, skipping ids not in the run", () => {
    const one = { id: "t1", name: "Refunds" };
    const byId = new Map([
      ["t1", one],
      ["s1", one],
      ["t2", { id: "t2", name: "Billing" }],
    ]);
    expect(
      categoriesFor(["t1", "s1", "gone", "t2"], byId).map((c) => c.name),
    ).toEqual(["Refunds", "Billing"]);
  });
});

// Degrees between two colours' hues, round the colour wheel.
function hueGap(a, b) {
  const hue = (color) => {
    const [r, g, bl] = decomposeColor(color)
      .values.slice(0, 3)
      .map((v) => v / 255);
    const max = Math.max(r, g, bl);
    const d = max - Math.min(r, g, bl);
    if (!d) return 0;
    const h =
      max === r ? (g - bl) / d : max === g ? (bl - r) / d + 2 : (r - g) / d + 4;
    return (h * 60 + 360) % 360;
  };
  const gap = Math.abs(hue(a) - hue(b));
  return Math.min(gap, 360 - gap);
}
