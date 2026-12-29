import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";

// Every editor uses quill 2 directly; the react-quill wrapper (and the quill
// 1.3.7 it pulled in) is gone. The name is assembled so this file never
// matches its own pattern.
const PKG = ["react", "quill"].join("-");
const SELF = "src/__tests__/unit/react-quill-removal.test.ts";
const SOURCE_FILE = /\.(?:[cm]?jsx?|tsx?|css|scss)$/;
// import x from "pkg" / import "pkg" / export ... from "pkg" / import("pkg") /
// require("pkg") / CSS @import "pkg" or url(pkg), each also with a /subpath.
const IMPORT_OF_PKG = new RegExp(
  String.raw`(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*|@import\s+(?:url\(\s*)?)["']?${PKG}(?:["'/])`,
);

const read = (path: string) => readFileSync(path, "utf8");

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(path);
    return SOURCE_FILE.test(entry.name) ? [path] : [];
  });
}

describe("react-quill removal", () => {
  it("leaves no src file importing the package", () => {
    const offenders = sourceFiles("src")
      .map((path) => relative(process.cwd(), path).split("\\").join("/"))
      .filter((path) => path !== SELF)
      .filter((path) => IMPORT_OF_PKG.test(read(path)));
    expect(offenders).toEqual([]);
  });

  it("matches the import forms it guards against", () => {
    for (const line of [
      `import ReactQuill from "${PKG}";`,
      `import "${PKG}/dist/quill.snow.css";`,
      `export { default } from '${PKG}';`,
      `const Q = lazy(() => import("${PKG}"));`,
      `const Q = require("${PKG}");`,
      `@import "${PKG}/dist/quill.snow.css";`,
    ]) {
      expect(line).toMatch(IMPORT_OF_PKG);
    }
    for (const line of [
      'import Quill from "quill";',
      'import "quill/dist/quill.snow.css";',
      `import X from "${PKG}-new";`,
    ]) {
      expect(line).not.toMatch(IMPORT_OF_PKG);
    }
  });

  // The wrapper used to load the snow theme CSS app-wide as a side effect;
  // dashboard layout and the Quill export helper now load it from quill 2 so
  // every snow-themed editor receives it without loading it on auth routes.
  it("loads the quill 2 snow theme CSS from dashboard layout and quill export helper", () => {
    const SNOW_IMPORT = /^import\s+["']quill\/dist\/quill\.snow\.css["'];?\s*$/m;
    expect(read("src/layouts/dashboard/index.jsx")).toMatch(SNOW_IMPORT);
    expect(read("src/utils/quillHtmlExport.js")).toMatch(SNOW_IMPORT);
    expect('// import "quill/dist/quill.snow.css";').not.toMatch(SNOW_IMPORT);
  });

  it("drops the package from dependencies and keeps quill 2", () => {
    const { dependencies } = JSON.parse(read("package.json"));
    expect(dependencies).not.toHaveProperty(PKG);
    expect(dependencies.quill).toMatch(/^\^2\./);
  });
});
