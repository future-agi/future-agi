import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  readRememberedProjectSource,
  rememberProjectSource,
} from "../projectSourceHint";

const STORAGE_KEY = "observe-project-source-v1";

describe("projectSourceHint", () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it.each(["observe", "prototype", "demo", "simulator", "future-direct-write"])(
    "returns the source last read for the project (%s)",
    (source) => {
      rememberProjectSource("project-1", source);
      expect(readRememberedProjectSource("project-1")).toBe(source);
      expect(readRememberedProjectSource("project-2")).toBeNull();
    },
  );

  it("replaces the remembered source with the newest read", () => {
    rememberProjectSource("project-1", "observe");
    rememberProjectSource("project-1", "simulator");
    expect(readRememberedProjectSource("project-1")).toBe("simulator");
  });

  it.each([undefined, null, "", 42])(
    "ignores an unresolved source (%s)",
    (source) => {
      rememberProjectSource("project-1", source);
      expect(readRememberedProjectSource("project-1")).toBeNull();
    },
  );

  it("never remembers anything without a project id", () => {
    rememberProjectSource(null, "observe");
    rememberProjectSource(undefined, "observe");
    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull();
    expect(readRememberedProjectSource(null)).toBeNull();
  });

  it("keeps only the 50 most recently read projects", () => {
    for (let i = 0; i < 55; i += 1) {
      rememberProjectSource(`project-${i}`, "observe");
    }
    // Reading an old project again makes it the newest.
    rememberProjectSource("project-5", "prototype");
    rememberProjectSource("project-56", "observe");
    const stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}");
    expect(Object.keys(stored)).toHaveLength(50);
    expect(readRememberedProjectSource("project-6")).toBeNull();
    expect(readRememberedProjectSource("project-7")).toBe("observe");
    expect(readRememberedProjectSource("project-5")).toBe("prototype");
    expect(readRememberedProjectSource("project-56")).toBe("observe");
  });

  it("treats unreadable storage as nothing remembered", () => {
    window.localStorage.setItem(STORAGE_KEY, "not json");
    expect(readRememberedProjectSource("project-1")).toBeNull();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(["observe"]));
    expect(readRememberedProjectSource("0")).toBeNull();
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ "project-1": { source: "observe" } }),
    );
    expect(readRememberedProjectSource("project-1")).toBeNull();
  });

  it("does not throw when storage is unavailable", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(() => rememberProjectSource("project-1", "observe")).not.toThrow();
    expect(readRememberedProjectSource("project-1")).toBeNull();
  });
});
