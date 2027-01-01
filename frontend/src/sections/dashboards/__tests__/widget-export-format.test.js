import { describe, expect, it } from "vitest";
import {
  buildWidgetCopyTsv,
  buildWidgetExportCsv,
  buildWidgetTable,
  formatWidgetTsvCell,
} from "../widgetExportFormat";

describe("widgetExportFormat", () => {
  describe("buildWidgetExportCsv", () => {
    it("prefixes leading spreadsheet trigger characters in string series names while keeping finite negative numbers unprefixed", () => {
      const header = ["Metric", "Average", "2026-12-01"];
      const rows = [
        ["=SUM(A1:A2)", -0.5, -12.25],
        ["+1+2", 1.25, 0],
        ["-delta", 0, -3],
        ["@handle(1)", "—", ""],
        ["@handle", "—", ""],
      ];

      const csv = buildWidgetExportCsv(header, rows);
      const lines = csv.trimEnd().split("\r\n");

      expect(lines[0]).toBe("Metric,Average,2026-12-01");
      expect(lines[1]).toBe("'=SUM(A1:A2),-0.5,-12.25");
      expect(lines[2]).toBe("'+1+2,1.25,0");
      expect(lines[3]).toBe("'-delta,0,-3");
      expect(lines[4]).toBe("'@handle(1),—,");
      // A plain name is no formula.
      expect(lines[5]).toBe("@handle,—,");
    });

    it("keeps computed scalar averages as finite numbers so negative averages are not prefixed", () => {
      const { header, rows } = buildWidgetTable({
        previewSeries: [
          {
            name: "=avg_metric",
            aggregation: "avg",
            data: [
              { x: "0-1", y: -0.5 },
              { x: "1-2", y: null },
            ],
          },
        ],
        aggColumnLabel: "Average",
        isDistributionChart: true,
        formatBucket: (x) => x,
        getSeriesScalar: () => -0.5,
      });

      expect(rows[0][1]).toBe(-0.5);
      expect(rows[0][2]).toBe(-0.5);
      expect(rows[0][3]).toBe("");

      const csv = buildWidgetExportCsv(header, rows);
      const lines = csv.trimEnd().split("\r\n");
      expect(lines[1]).toBe("'=avg_metric,-0.5,-0.5,");
    });
  });

  describe("formatWidgetTsvCell and buildWidgetCopyTsv", () => {
    it("flattens embedded tabs and newlines before checking leading characters", () => {
      expect(formatWidgetTsvCell("a\tb\rc\nd")).toBe("a b c d");
      expect(formatWidgetTsvCell("\t=1+1")).toBe("' =1+1");
      expect(formatWidgetTsvCell("\n+SUM(A1)")).toBe("' +SUM(A1)");
    });

    it("prefixes leading double quotes with optional leading spaces", () => {
      expect(formatWidgetTsvCell('"=1+1"')).toBe('\'"=1+1"');
      expect(formatWidgetTsvCell('  "quoted"')).toBe('\'  "quoted"');
    });

    it("prefixes leading trigger characters in strings while keeping numbers and plain names unprefixed", () => {
      expect(formatWidgetTsvCell("=SUM(A1)")).toBe("'=SUM(A1)");
      expect(formatWidgetTsvCell("+10+1")).toBe("'+10+1");
      expect(formatWidgetTsvCell("-label")).toBe("'-label");
      expect(formatWidgetTsvCell("@SUM(1)")).toBe("'@SUM(1)");
      expect(formatWidgetTsvCell("+10")).toBe("+10");
      expect(formatWidgetTsvCell("@mention")).toBe("@mention");
      expect(formatWidgetTsvCell(-0.5)).toBe("-0.5");
      expect(formatWidgetTsvCell(42)).toBe("42");
      expect(formatWidgetTsvCell("")).toBe("");
    });

    it("formats header and rows as tab-separated lines", () => {
      const tsv = buildWidgetCopyTsv(
        ["Metric", "Average", "Bucket"],
        [
          ["=foo\tbar", -0.5, 10],
          [' "quoted"', 2, ""],
        ],
      );

      expect(tsv).toBe(
        [
          "Metric\tAverage\tBucket",
          "'=foo bar\t-0.5\t10",
          "' \"quoted\"\t2\t",
        ].join("\n"),
      );
    });
  });
});
