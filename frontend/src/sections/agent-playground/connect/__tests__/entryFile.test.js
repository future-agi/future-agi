import { describe, expect, it } from "vitest";
import {
  ENTRY_PATH_ERROR,
  entryError,
  entryOptionsOf,
  isValidEntryPath,
  pickedEntry,
} from "../entryFile";

describe("entry file rules", () => {
  it.each(["src/server.ts", "server.py", "a/b-c/d_e.js", "agents/v1.2/app.py"])(
    "takes %s as a relative file path",
    (path) => {
      expect(isValidEntryPath(path)).toBe(true);
    },
  );

  it.each([
    "",
    "../server.ts",
    "src/../server.ts",
    "./server.ts",
    "/src/server.ts",
    "src/",
    "src//server.ts",
    "src/my server.ts",
    "a".repeat(513),
  ])("refuses %s", (path) => {
    expect(isValidEntryPath(path)).toBe(false);
  });

  it("puts the scan's entry first when its options leave it out", () => {
    expect(
      entryOptionsOf({
        entry: "src/main.ts",
        entryOptions: [{ path: "src/server.ts", reason: "start_command" }],
      }),
    ).toEqual([
      { path: "src/main.ts", reason: "picked" },
      { path: "src/server.ts", reason: "start_command" },
    ]);
  });

  it("drops options outside the format and reads an older scan as its entry only", () => {
    expect(
      entryOptionsOf({
        entry: "main.py",
        entryOptions: [
          { path: "../x.py", reason: "runnable" },
          { path: "app.py", reason: "unknown" },
          { path: "main.py", reason: "picked" },
        ],
      }),
    ).toEqual([{ path: "main.py", reason: "picked" }]);
    expect(entryOptionsOf({ entry: "main.py" })).toEqual([
      { path: "main.py", reason: "picked" },
    ]);
    expect(entryOptionsOf(null)).toEqual([]);
  });

  it("accepts an offered path, or a typed path inside the agent's folder", () => {
    const options = [{ path: "shared/server.py", reason: "start_command" }];

    expect(entryError("", { folder: "agents/support" })).toBeNull();
    expect(
      entryError("shared/server.py", { folder: "agents/support", options }),
    ).toBeNull();
    expect(
      entryError("agents/support/app.py", { folder: "agents/support" }),
    ).toBeNull();
    expect(
      entryError("agents/billing/app.py", { folder: "agents/support/" }),
    ).toBe("Pick a file inside agents/support/, the agent's folder.");
    expect(entryError("../app.py", { folder: "" })).toBe(ENTRY_PATH_ERROR);
    expect(entryError("bin/run.ts")).toBeNull();
  });

  it("falls back to the scan's entry when nothing is typed", () => {
    expect(pickedEntry("  ", "src/main.ts")).toBe("src/main.ts");
    expect(pickedEntry(" src/server.ts ", "src/main.ts")).toBe("src/server.ts");
    expect(pickedEntry("", "")).toBe("");
  });
});
