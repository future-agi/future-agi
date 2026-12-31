import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const read = (path: string) => readFileSync(path, "utf8");

describe("Keys route chunk", () => {
  it("does not pull the markdown renderer into the key actions", () => {
    for (const path of [
      "src/sections/keys/list/KeyRowMenu.jsx",
      "src/sections/keys/view/dev-keys-view.jsx",
    ]) {
      expect(read(path)).not.toMatch(/sections\/common\/CellMarkdown/);
    }
  });

  it("loads the create dialog only when it is opened", () => {
    const view = read("src/sections/keys/view/dev-keys-view.jsx");
    expect(view).not.toMatch(/from\s+["']\.\/CreateApiKey["']/);
    expect(view).toContain('import("../connect/ConnectDialog")');
  });

  it("imports the table directly, not through the data-table barrel", () => {
    const view = read("src/sections/keys/view/dev-keys-view.jsx");
    expect(view).not.toMatch(/from\s+["']src\/components\/data-table["']/);
  });
});
