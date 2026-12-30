import { describe, expect, it } from "vitest";
import { safeDocumentUrl } from "../safeDocumentUrl";

describe("safeDocumentUrl", () => {
  it.each([
    "https://files.example.test/report.pdf",
    "https://files.example.test/report?version=7&sig=a%2Fb#page=2",
    "http://localhost:9000/bucket/documents/ds-1/3f0c9a",
    "HTTPS://files.example.test/report.pdf",
    "blob:https://app.example.test/2f1c",
    "/media/report.pdf",
    "/media/report.pdf?next=//files.example.test",
  ])("returns %s as written", (url) => {
    expect(safeDocumentUrl(url)).toBe(url);
  });

  it.each([
    ["a leading space", " https://files.example.test/a"],
    ["a trailing space", "https://files.example.test/a "],
    ["a space on both sides", " https://files.example.test/a "],
    ["a space inside", "https://files.example.test/a b"],
    ["a trailing tab", "https://files.example.test/a\t"],
    ["a trailing carriage return", "https://files.example.test/a\r"],
    ["a trailing line feed", "https://files.example.test/a\n"],
    ["a line feed inside", "http://files.example.test/a\nb"],
    ["a leading control character", "\u0001https://files.example.test/a"],
    ["a trailing null character", "https://files.example.test/a\0"],
    ["a space in a path", "/media/ x"],
    ["a leading space on a path", " /media/x"],
    ["a trailing tab on a path", "/media/x\t"],
    ["a no-break space in a path", "/media/\u00a0x"],
    ["a carriage return in a path", "/media/\rx"],
    ["a null character in a path", "/media/\0x"],
    ["a unit separator in a path", "/media/\x1fx"],
    ["a delete character in a path", "/media/\x7fx"],
    ["a leading space on a blob: address", " blob:https://app.test/2f1c"],
    ["a trailing tab on a blob: address", "blob:https://app.test/2f1c\t"],
    ["a delete character in a blob: address", "blob:https://app.test/\x7f"],
  ])("returns an empty address for %s", (_name, value) => {
    expect(safeDocumentUrl(value)).toBe("");
  });

  it.each([
    // eslint-disable-next-line no-script-url -- refusal case
    ["a script address", "javascript:alert(1)"],
    // eslint-disable-next-line no-script-url -- refusal case
    ["a script address that ends in .pdf", "javascript:alert(1)//x.pdf"],
    // eslint-disable-next-line no-script-url -- refusal case
    ["a mixed-case script address", "JaVaScRiPt:alert(1)"],
    ["a script address after spaces", "  \n\tjavascript:alert(1)"],
    ["a script address after a control character", "\u0001javascript:alert(1)"],
    ["a script address split by a tab", "java\tscript:alert(1)"],
    ["a script address split by a line break", "java\nscript:alert(1)"],
    ["a vbscript address", "vbscript:msgbox(1)"],
    ["an HTML data address", "data:text/html,<script>alert(1)</script>"],
    ["a mixed-case data address", "DaTa:text/html;base64,PHA+"],
    ["a PDF data address", "data:application/pdf;base64,JVBERi0="],
    ["a file address", "file:///etc/hosts"],
    ["a protocol-relative address", "//files.example.test/report.pdf"],
    ["a protocol-relative address after a space", " //files.example.test/a"],
    ["a slash and a backslash", "/\\files.example.test/report.pdf"],
    ["slashes split by a tab", "/\t/files.example.test/report.pdf"],
    ["a scheme without slashes", "https:files.example.test/report.pdf"],
    ["a scheme without a host", "https://"],
    ["a host with a space", "https://files example.test/report.pdf"],
    ["a bare file name", "report.pdf"],
    ["an empty value", ""],
    ["a blank value", "   "],
    ["null", null],
    ["undefined", undefined],
    ["a number", 7],
    ["an object", { url: "https://files.example.test/report.pdf" }],
  ])("returns an empty address for %s", (_name, value) => {
    expect(safeDocumentUrl(value)).toBe("");
  });
});
