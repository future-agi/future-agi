import { describe, expect, it } from "vitest";
import {
  compareWithBaseline,
  countErrors,
  parseErrors,
} from "../../scripts/check-types-baseline.mjs";

const OUTPUT = `src/a.ts(3,5): error TS2322: Type 'string' is not assignable to type 'number'.
  The expected type comes from property 'size'.
src/a.ts(9,1): error TS2322: Type 'null' is not assignable to type 'number'.
src/b.tsx(1,1): error TS18046: 'page' is of type 'unknown'.
src/C.jsx(1,1): error TS1149: File name differs from already included file name only in casing.
Found 4 errors.`;
const errors = parseErrors(OUTPUT);
const recorded = countErrors(errors);

describe("type check baseline", () => {
  it("counts errors per file and code, without macOS's casing errors", () => {
    expect(recorded).toEqual({
      "src/a.ts": { TS2322: 2 },
      "src/b.tsx": { TS18046: 1 },
    });
  });

  it("passes the recorded errors wherever they moved in the file", () => {
    const moved = parseErrors(OUTPUT.replace("(3,5)", "(40,5)"));
    expect(compareWithBaseline(moved, recorded)).toEqual({
      added: [],
      fixed: false,
    });
  });

  it("fails one more error of a kind the file already has", () => {
    const { added } = compareWithBaseline(errors, {
      ...recorded,
      "src/a.ts": { TS2322: 1 },
    });
    expect(added).toMatchObject([
      { file: "src/a.ts", code: "TS2322", count: 2, allowed: 1 },
    ]);
    expect(added[0].lines).toHaveLength(2);
  });

  it("fails an error in a file with none recorded", () => {
    const { added } = compareWithBaseline(errors, {
      "src/a.ts": { TS2322: 2 },
    });
    expect(added.map(({ file }) => file)).toEqual(["src/b.tsx"]);
  });

  it("fails a compiler setting that is refused", () => {
    const refused = parseErrors("error TS5023: Unknown compiler option 'x'.");
    expect(compareWithBaseline(refused, {}).added).toHaveLength(1);
  });

  it("says when a recorded error is gone", () => {
    expect(compareWithBaseline([], recorded)).toEqual({
      added: [],
      fixed: true,
    });
  });
});
