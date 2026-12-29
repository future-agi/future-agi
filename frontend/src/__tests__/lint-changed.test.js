import { describe, expect, it } from "vitest";
import { addedMessages } from "../../scripts/lint-changed.mjs";

const unused = (name, line) => ({
  ruleId: "no-unused-vars",
  message: `'${name}' is defined but never used.`,
  severity: 1,
  line,
  column: 1,
});
const log = (line) => ({
  ruleId: "no-console",
  message: "Unexpected console statement.",
  severity: 1,
  line,
  column: 1,
});

describe("addedMessages", () => {
  it("reports everything in a new file", () => {
    expect(addedMessages([unused("a", 1), log(2)], "a\nlog")).toHaveLength(2);
  });

  it("doesn't report a problem that only moved to another line", () => {
    const added = addedMessages(
      [log(3)],
      "\n\nconsole.log(1)",
      [log(1)],
      "console.log(1)",
    );
    expect(added).toEqual([]);
  });

  it("doesn't report a moved problem whose text names its line", () => {
    const rebuilt = (line) => ({
      ruleId: "react/jsx-no-constructed-context-values",
      message: `The 'value' object (at line ${line}) passed as the value prop to the Context provider (at line ${line + 4}) changes every render.`,
      severity: 1,
      line: line + 4,
      column: 1,
    });
    const text = "const value = {};\n\n\n\n<Context.Provider value={value}>";
    expect(
      addedMessages([rebuilt(3)], `\n\n${text}`, [rebuilt(1)], text),
    ).toEqual([]);
  });

  it("reports an unchanged line the change left unused", () => {
    const text = 'import a from "a";';
    const added = addedMessages([unused("a", 1)], text, [], `${text}\nrun(a);`);
    expect(added).toEqual([unused("a", 1)]);
  });

  it("points at the added line when the file already had the same problem", () => {
    const added = addedMessages(
      [log(1), log(2)],
      "console.log(2)\nconsole.log(1)",
      [log(1)],
      "console.log(1)",
    );
    expect(added).toEqual([log(1)]);
  });
});
