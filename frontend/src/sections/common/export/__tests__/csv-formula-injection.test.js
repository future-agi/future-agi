import { describe, expect, it } from "vitest";
import { sanitizeCsvFormula, toCsv } from "../writers";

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

  it.each([
    "-5",
    "-1,234.50",
    "+4915",
    "-5%",
    "-",
    "+14155550100",
    "+1 (415) 555-0100",
    "@cf/meta/llama-3.1-8b",
    "- Paris",
    "- too long\n- too vague",
  ])("leaves a number and plain text alone: %j", (text) => {
    expect(sanitizeCsvFormula(text)).toBe(text);
  });

  it.each([
    "=1+1",
    "+1+1",
    "-2+3",
    "@SUM(1)",
    "-cmd",
    "- x|' /C calc'!A0",
    '- HYPERLINK("https://example.com")',
    "- 1=1",
    "\t-5",
    "\r-5",
    "-٥",
    "-5\n=1+1",
  ])("still escapes what may be a formula: %j", (text) => {
    expect(sanitizeCsvFormula(text)).toBe(`'${text}`);
  });

  it("writes headers and values as they are when told to", () => {
    const rows = [{ a: "=1+1", b: "- a (b)", c: 'x, "y"' }];
    const cols = [{ key: "a", label: "=A" }, "b", "c"];
    expect(toCsv(rows, cols, { escapeFormulas: false })).toBe(
      '=A,b,c\r\n=1+1,- a (b),"x, ""y"""\r\n',
    );
    expect(toCsv(rows, cols)).toBe(
      '\'=A,b,c\r\n\'=1+1,\'- a (b),"x, ""y"""\r\n',
    );
  });
});
