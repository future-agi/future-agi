import { describe, expect, it } from "vitest";
import { toCsv } from "../writers";

describe("CSV formula injection neutralization (OME-1854)", () => {
  it("neutralizes OWASP spreadsheet formula triggers (=, +, -, @, tab, CR, leading whitespace)", () => {
    const rows = [
      {
        id: 1,
        cmd: "=CMD|' /C calc'!A0",
        plus: "+1+1",
        at: "@SUM(1+1)*cmd|' /C calc'!A0",
        minus: "-2+3",
        tab: '\t=HYPERLINK("http://evil.com","click")',
        cr: "\r=1+1",
        spaced: "   =2+2",
        negNum: -42.5,
        obj: { level: "edit" },
        safe: "normal text",
      },
    ];
    const cols = [
      { key: "id", label: "ID" },
      { key: "cmd", label: "Cmd" },
      { key: "plus", label: "Plus" },
      { key: "at", label: "At" },
      { key: "minus", label: "Minus" },
      { key: "tab", label: "Tab" },
      { key: "cr", label: "CR" },
      { key: "spaced", label: "Spaced" },
      { key: "negNum", label: "NegNum" },
      { key: "obj", label: "Obj" },
      { key: "safe", label: "Safe" },
    ];
    const csv = toCsv(rows, cols);
    const [headerLine, dataLine] = csv.split("\r\n");

    expect(headerLine).toBe("ID,Cmd,Plus,At,Minus,Tab,CR,Spaced,NegNum,Obj,Safe");
    expect(dataLine).toContain("'=CMD|' /C calc'!A0");
    expect(dataLine).toContain("'+1+1");
    expect(dataLine).toContain("'@SUM(1+1)*cmd|' /C calc'!A0");
    expect(dataLine).toContain("'-2+3");
    expect(dataLine).toContain(
      "\"'\t=HYPERLINK(\"\"http://evil.com\"\",\"\"click\"\")\"",
    );
    expect(dataLine).toContain("'\r=1+1");
    expect(dataLine).toContain("'   =2+2");
    expect(dataLine).toContain('"{""level"":""edit""}"');
    // Pure numeric negative literal and benign string remain untouched.
    expect(dataLine).toContain(",-42.5,");
    expect(dataLine).toContain(",normal text");
  });

  const written = (text) =>
    toCsv([{ v: text }], ["v"]).slice("v\r\n".length, -"\r\n".length);

  it.each(["-0.5", "+4915123456", "-3", "-.5", "-1e-3", "-5%", "+2.", "-"])(
    "keeps %s, a number or a lone sign that a cell holds as text",
    (text) => {
      expect(written(text)).toBe(text);
    },
  );

  it("keeps a number with thousands separators or a line break after it", () => {
    expect(written("-1,234.50")).toBe('"-1,234.50"');
    expect(written("-0.5\n")).toBe('"-0.5\n"');
  });

  it.each([
    "- first point",
    "-1+cmd|calc",
    "+1 555 0100",
    "-A1",
    "--5",
    "=5",
    "@handle",
  ])("still marks %s, which starts a formula", (text) => {
    expect(written(text)).toBe(`'${text}`);
  });
});
