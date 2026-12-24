import { afterEach, describe, expect, it, vi } from "vitest";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { topicsOverview } from "../topicsFromInsights";
import {
  csvCell,
  csvSampleLine,
  saveCsv,
  topicsCsv,
  topicsCsvName,
} from "../topicsCsv";

const run = runFixture.result;
const config = configsFixture.result.configs.find(
  (c) => c.id === run.config_id,
);
const overview = topicsOverview("short", config, run);

// A line's cells as a spreadsheet splits them on `sep`; a separator inside
// quotes stays in its cell.
const cellsOf = (line, sep) =>
  line.split(new RegExp(`${sep}(?=(?:[^"]*"[^"]*")*[^"]*$)`));

describe("topicsCsv", () => {
  it("starts with the sample, so the file never reads as all sessions", () => {
    const [first, header] = topicsCsv(overview).split("\n");
    expect(first).toBe(
      `"From report ${config.id}: sample of 108 sessions, as of ${run.finished_at}"`,
    );
    expect(csvSampleLine(overview.sample)).toContain("sample of 108 sessions");
    expect(header).toBe(
      '"Topic","Sessions","Share %","Resolution rate %","Resolved","Partly","Escalated","Unresolved"',
    );
  });

  it("writes one row per topic with its share, rate and outcomes", () => {
    const lines = topicsCsv(overview).split("\n");
    expect(lines).toHaveLength(2 + overview.topics.length);
    const [first] = overview.topics;
    const { resolved, partial, escalated, unresolved } = first.outcomes;
    expect(lines[2]).toBe(
      [
        `"${first.name}"`,
        first.sessions,
        Math.round(first.share * 1000) / 10,
        Math.round(first.measure.value * 1000) / 10,
        resolved,
        partial,
        escalated,
        unresolved,
      ].join(","),
    );
  });

  it("follows the order it is given", () => {
    const reversed = [...overview.topics].reverse();
    const names = topicsCsv(overview, reversed)
      .split("\n")
      .slice(2)
      .map((line) => cellsOf(line, ",")[0]);
    expect(names).toEqual(reversed.map((t) => `"${t.name}"`));
  });

  it("leaves the rate and outcomes blank for a topic with none", () => {
    const plain = {
      ...overview,
      topics: [
        {
          name: "Billing",
          sessions: 4,
          share: 1,
          outcomes: null,
          measure: { value: null },
        },
      ],
    };
    expect(topicsCsv(plain).split("\n")[2]).toBe('"Billing",4,100,,,,,');
  });

  it("keeps a name with a semicolon in one cell under semicolon import", () => {
    const name = "Refunds; =1+1";
    const line = topicsCsv({
      ...overview,
      topics: [
        {
          name,
          sessions: 2,
          share: 1,
          outcomes: null,
          measure: { value: null },
        },
      ],
    }).split("\n")[2];
    expect(cellsOf(line, ",")).toEqual([
      `"${name}"`,
      "2",
      "100",
      "",
      "",
      "",
      "",
      "",
    ]);
    // Split on semicolons, as some regional settings do, the quoted name
    // stays whole, so no cell starts with "=".
    const regional = cellsOf(line, ";");
    expect(regional).toHaveLength(1);
    expect(regional[0].startsWith(`"${name}"`)).toBe(true);
  });
});

describe("csvCell", () => {
  it("quotes all text, doubling its quotes, and leaves numbers bare", () => {
    expect(csvCell("Shoppers, Account Holders")).toBe(
      '"Shoppers, Account Holders"',
    );
    expect(csvCell('The "late" order')).toBe('"The ""late"" order"');
    expect(csvCell("two\nlines")).toBe('"two\nlines"');
    expect(csvCell("Billing; Refunds")).toBe('"Billing; Refunds"');
    expect(csvCell("Billing")).toBe('"Billing"');
    expect(csvCell(null)).toBe("");
    expect(csvCell(0)).toBe("0");
    expect(csvCell(41.7)).toBe("41.7");
  });

  it("keeps a name a spreadsheet would run as a formula as text", () => {
    expect(csvCell("=SUM(A1)")).toBe(`"'=SUM(A1)"`);
    expect(csvCell("+1 refunds")).toBe(`"'+1 refunds"`);
    expect(csvCell("@mention")).toBe(`"'@mention"`);
    expect(csvCell("-, dash")).toBe(`"'-, dash"`);
    expect(csvCell(" =1+1")).toBe(`"' =1+1"`);
  });
});

describe("topicsCsvName", () => {
  it("names the file topics-<project>-<lens>.csv", () => {
    expect(topicsCsvName("Harbor & Pine Support", "p1", "short")).toBe(
      "topics-harbor-pine-support-short.csv",
    );
  });

  it("uses the project id when the name is missing or has no letters", () => {
    expect(topicsCsvName(undefined, "1b9823aa", "want")).toBe(
      "topics-1b9823aa-want.csv",
    );
    expect(topicsCsvName("日本", "p1", "feel")).toBe("topics-p1-feel.csv");
  });

  it("names the grouping by its name when it has one", () => {
    expect(
      topicsCsvName("support-agent", "p1", "want", "What users want"),
    ).toBe("topics-support-agent-what-users-want.csv");
  });

  it("names a live grouping by its id when its name has no letters", () => {
    expect(topicsCsvName("support-agent", "p1", "lens-9", "日本")).toBe(
      "topics-support-agent-lens-9.csv",
    );
  });
});

describe("saveCsv", () => {
  const { createObjectURL, revokeObjectURL } = URL;
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
  });

  it("downloads the text under the file name", () => {
    vi.useFakeTimers();
    const created = [];
    URL.createObjectURL = vi.fn((blob) => {
      created.push(blob);
      return "blob:topics";
    });
    URL.revokeObjectURL = vi.fn();
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function record() {
        expect(this.download).toBe("topics-alpha-short.csv");
        expect(this.getAttribute("href")).toBe("blob:topics");
      });
    saveCsv("a,b", "topics-alpha-short.csv");
    expect(click).toHaveBeenCalledTimes(1);
    expect(created[0].type).toBe("text/csv;charset=utf-8");
    // A 3-byte UTF-8 byte order mark, then "a,b".
    expect(created[0].size).toBe(6);
    // The link is gone once clicked.
    expect(document.querySelector("a[download]")).toBeNull();
    // The URL is let go once the download has started.
    vi.runAllTimers();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:topics");
  });
});
