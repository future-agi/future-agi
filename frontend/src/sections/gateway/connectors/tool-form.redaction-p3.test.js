import { describe, expect, it } from "vitest";
import { resultText } from "./tool-form";

const reply = (text) => ({ content: [{ type: "text", text }] });
// The existing hidden form: a plain "Credential:" line withholds the text.
const HIDDEN = resultText(reply("Credential: walk-not-shown-0"));

function expectHidden(text, value) {
  const shown = resultText(reply(text));
  expect(shown).not.toContain(value);
  expect(shown).toBe(HIDDEN);
}

describe("result redaction for equals lines and table cells", () => {
  it("withholds plain text with a Credential = line", () => {
    expectHidden(
      "Account details\nCredential = walk-not-shown-a\nRegion: us",
      "walk-not-shown-a",
    );
  });

  it("withholds Credential lines in other cases and spacings", () => {
    for (const line of [
      "credential: walk-not-shown-b",
      "CREDENTIAL : walk-not-shown-b",
      "Credential:walk-not-shown-b",
      "  credential   :   walk-not-shown-b",
      "credential=walk-not-shown-b",
      "CREDENTIAL\t=\twalk-not-shown-b",
      "  Credential   =   walk-not-shown-b",
      "- credential = walk-not-shown-b",
      "**Credentials** = walk-not-shown-b",
    ]) {
      expectHidden(`Account details\n${line}\nRegion: us`, "walk-not-shown-b");
    }
  });

  it("withholds a markdown table with a secret-like header cell", () => {
    for (const name of [
      "Credential",
      "Credentials",
      "Token",
      "Tokens",
      "API key",
      "API keys",
      "Secret",
      "Secrets",
    ]) {
      expectHidden(
        `Account\n\n| Region | ${name} |\n| --- | :---: |\n| us | walk-not-shown-c |`,
        "walk-not-shown-c",
      );
      expectHidden(
        `${name} | Region\n---|---\nwalk-not-shown-c | us`,
        "walk-not-shown-c",
      );
    }
  });

  it("withholds an HTML table with a secret-like header cell", () => {
    for (const name of ["Credential", "Tokens", "API key", "Secrets"]) {
      expectHidden(
        `<table><thead><tr><th>Region</th><th scope="col">${name}</th></tr></thead>` +
          "<tbody><tr><td>us</td><td>walk-not-shown-c</td></tr></tbody></table>",
        "walk-not-shown-c",
      );
      expectHidden(
        `<TABLE>\n  <TR><TH><b>${name}</b></TH></TR>\n  <TR><TD>walk-not-shown-c</TD></TR>\n</TABLE>`,
        "walk-not-shown-c",
      );
    }
  });

  it("withholds a key/value list whose name cell is secret-like", () => {
    for (const text of [
      "| Field | Value |\n|---|---|\n| Region | us |\n| API key | walk-not-shown-d |",
      "| Region | us |\n| **Token** | walk-not-shown-d |",
      "Field | Value\n--- | ---\nRegion | us\nSecrets | walk-not-shown-d",
      "<table><tr><td>Region</td><td>us</td></tr><tr><td>Credential</td><td>walk-not-shown-d</td></tr></table>",
      "<table><tr><th>API keys</th><td>walk-not-shown-d</td></tr></table>",
      "<dl><dt>Region</dt><dd>us</dd><dt>Secret</dt><dd>walk-not-shown-d</dd></dl>",
    ]) {
      expectHidden(text, "walk-not-shown-d");
    }
  });

  it("withholds blockquoted, one-column, commented and encoded table cells", () => {
    for (const text of [
      "> | Region | _Token_ |\n> | --- | --- |\n> | us | walk-not-shown-f |",
      "Token\n|---|\n| walk-not-shown-f |",
      "<table><tr><!-- account --><td>API key</td><td>walk-not-shown-f</td></tr></table>",
      '<table><tr><th title="a<b">Secret</th></tr><tr><td>walk-not-shown-f</td></tr></table>',
      "<table><tr><th>&#84;oken</th></tr><tr><td>walk-not-shown-f</td></tr></table>",
      "<table><tr><th>API&nbsp;key</th></tr><tr><td>walk-not-shown-f</td></tr></table>",
    ]) {
      expectHidden(text, "walk-not-shown-f");
    }
  });

  it("still withholds a colon line whose name holds an equals sign", () => {
    expectHidden(
      'items[kind="a"].secret_key: walk-not-shown-g',
      "walk-not-shown-g",
    );
  });

  it("reads a very wide table without failing", () => {
    const columns = Array.from({ length: 150000 }, (_, index) => `c${index}`);
    const text = `| ${columns.join(" | ")} |\n|${" --- |".repeat(columns.length)}`;
    expect(resultText(reply(text))).toBe(text);
  });

  it("keeps a lone leading pipe and non-table elements readable", () => {
    for (const text of [
      "| Password reset completed for the walk account",
      "<th-note>Password reset completed</th-note>",
    ]) {
      expect(resultText(reply(text))).toBe(text);
    }
  });

  it("keeps ordinary equals lines and tables readable", () => {
    for (const text of [
      "Summary\nRegion = us\nDomain = mg.walk.example.test",
      "| Region | Domain |\n|---|---|\n| us | mg.walk.example.test |",
      "| Field | Value |\n|---|---|\n| Domain | mg.walk.example.test |",
      "<table><tr><th>Region</th><th>Domain</th></tr><tr><td>us</td><td>mg.walk.example.test</td></tr></table>",
      "<dl><dt>Domain</dt><dd>mg.walk.example.test</dd></dl>",
    ]) {
      expect(resultText(reply(text))).toBe(text);
    }
  });
});
