import { describe, expect, it } from "vitest";
import { dsPalette } from "src/theme/ds-tokens";
import { CATEGORY_PALETTE } from "src/sections/projects/Insights/insightsDistribution";
import { railSegments, reportSegments } from "../runInsightsModel";

// Category colours come from the shared Insights rule (Instant eval's extended
// category hues in answerColors): data 1, 2, 4, 6 in order of size, then a
// lighter step of each, then text.disabled. Never cycled; a catch-all
// ("Other") is grey wherever it falls.
const tops = (n) =>
  Array.from({ length: n }, (_, i) => ({
    id: `cat-${i}`,
    level: 1,
    name: `Category ${i}`,
    stats: { count: 100 - i * 10, share: 0 },
  }));

const model = (categories, mode = "light") => ({
  categories,
  mode,
  // As Observe's report model orders them: largest first.
  order: categories.map((c) => c.id),
});

describe("run report category colours", () => {
  it.each(["light", "dark"])(
    "takes data 1, 2, 4, 6, their lighter steps, then grey, in %s mode",
    (mode) => {
      const palette = dsPalette(mode);
      const colours = reportSegments(model(tops(10), mode)).map((s) => s.color);
      expect(colours.slice(0, 4)).toEqual([
        palette.data[1],
        palette.data[2],
        palette.data[4],
        palette.data[6],
      ]);
      expect(colours.slice(4, 8)).toEqual(CATEGORY_PALETTE[mode].slice(4, 8));
      expect(colours.length).toBeGreaterThan(8);
      colours.slice(8).forEach((colour) => {
        expect(colour).toBe(palette.text.disabled);
      });
    },
  );

  it("never cycles back to the first colour", () => {
    const palette = dsPalette("light");
    const colours = reportSegments(model(tops(8))).map((s) => s.color);
    expect(colours.filter((c) => c === palette.data[1])).toHaveLength(1);
  });

  it("keeps a catch-all grey and out of the colour order", () => {
    const palette = dsPalette("light");
    const categories = [
      ...tops(2),
      { id: "other", level: 1, name: "Other", stats: { count: 95 } },
    ];
    const segments = reportSegments({
      categories,
      mode: "light",
      order: ["cat-0", "cat-1"],
    });
    const other = segments.find((s) => s.name === "Other");
    expect(other.color).toBe(palette.text.disabled);
    expect(segments.find((s) => s.id === "cat-1").color).toBe(palette.data[2]);
  });

  it("colours the rail's bar from the latest completed run", () => {
    const palette = dsPalette("light");
    const config = {
      latest_run: {
        status: "completed",
        created_at: "2026-11-30T09:20:00Z",
        distribution: [
          { category_id: "a", name: "Skips the identity check", count: 5 },
          { category_id: "b", name: "Falls for the manipulation", count: 3 },
        ],
      },
    };
    expect(railSegments(config, "light").map((s) => s.color)).toEqual([
      palette.data[1],
      palette.data[2],
    ]);
    expect(
      railSegments({ latest_run: { status: "running" } }, "light"),
    ).toEqual([]);
  });
});
