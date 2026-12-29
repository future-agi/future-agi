import { expect, it } from "vitest";
import { versionCohorts } from "../exploreModel";
import { detailMarker } from "../topicDetailData";

const attributes = [{ key: "code_sha" }, { key: "service_version" }];
const rows = ["v1", "v2", "v3"].flatMap((version, i) =>
  Array.from({ length: 100 }, (_, j) => ({
    unit_id: `${version}-${j}`,
    category_id: "book",
    time: `2026-11-0${i + 1}T02:30:00Z`,
    facets: {
      outcome: j < [98, 58, 96][i] ? "resolved" : "unresolved",
      attributes: { service_version: version, code_sha: `abc${i}` },
    },
  })),
);
const run = { settings: { attributes } };
const topic = { id: "book", stats: { count: rows.length } };

it("shows the failed release and recovery even when first and last days are similar", () => {
  const marker = detailMarker(topic, run, [...rows].reverse());
  expect(marker.key).toBe("service_version");
  expect(marker.date).toBe("2026-11-02");
  expect(marker.cohorts.map((group) => group.resolution)).toEqual([
    0.98, 0.58, 0.96,
  ]);
  expect(marker.cohorts.map((group) => group.sessions)).toEqual([
    100, 100, 100,
  ]);
});

it("does not infer complete version rates from duplicates or partial data", () => {
  expect(detailMarker(topic, run, rows.slice(1))).toBeNull();
  expect(detailMarker(topic, run, [rows[1], ...rows.slice(1)])).toBeNull();
  const missing = {
    ...rows[0],
    facets: { attributes: rows[0].facets.attributes },
  };
  expect(
    versionCohorts([missing, ...rows.slice(1)], attributes)[0].resolution,
  ).toBeNull();
  expect(
    versionCohorts([{ ...rows[0], time: null }, ...rows.slice(1)], attributes),
  ).toEqual([]);
});

it("retains overlap and counts by version instead of day", () => {
  const both = [{ ...rows[0], time: rows[100].time }, ...rows.slice(1)];
  const [first, second] = versionCohorts(both, attributes);
  expect(first.last).toBe(second.date);
  expect(first.resolution).toBe(0.98);
  expect(second.resolution).toBe(0.58);
});
