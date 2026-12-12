import { describe, expect, it } from "vitest";
import { toCsv } from "../writers";

describe("Wave-2 DSX P1-1: CSV formula injection neutralization", () => {
  it("neutralizes OWASP spreadsheet formula triggers (=, +, -, @, tab, CR, leading whitespace)", () => {
    const rows = [
      {
        id: 1,
        cmd: "=CMD|' /C calc'!A0",
        plus: "+1+1",
        at: "@SUM(1+1)*cmd|' /C calc'!A0",
        minus: "-2+3",
        tab: "\t=HYPERLINK(\"http://evil.com\",\"click\")",
        cr: "\r=1+1",
        spaced: "   =2+2",
        negNum: -42.5,
        safe: "normal text",
      },
    ];
    const cols = [
      "id",
      "cmd",
      "plus",
      "at",
      "minus",
      "tab",
      "cr",
      "spaced",
      "negNum",
      "safe",
    ];
    const csv = toCsv(rows, cols);
    const dataLine = csv.split("\r\n")[1];

    expect(dataLine).toContain("'=CMD|' /C calc'!A0");
    expect(dataLine).toContain("'+1+1");
    expect(dataLine).toContain("'@SUM(1+1)*cmd|' /C calc'!A0");
    expect(dataLine).toContain("'-2+3");
    expect(dataLine).toContain("\"'\\t=HYPERLINK(\"\"http://evil.com\"\",\"\"click\"\")\"".replace("\\t", "\t"));
    expect(dataLine).toContain("'\r=1+1");
    expect(dataLine).toContain("'   =2+2");
    // Pure numeric negative literal and benign string remain untouched.
    expect(dataLine).toContain(",-42.5,normal text");
  });
});
