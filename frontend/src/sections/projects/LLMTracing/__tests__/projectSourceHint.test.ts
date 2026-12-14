import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  readRememberedProjectSource,
  rememberProjectSource,
} from "../projectSourceHint";

const STORAGE_KEY = "observe-project-source-v1";

describe("projectSourceHint", () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it.each(["observe", "prototype", "demo", "simulator"])(
    "returns the source last read for the project (%s)",
    (source) => {
      rememberProjectSource("project-1", source);
      expect(readRememberedProjectSource("project-1")).toBe(source);
      expect(readRememberedProjectSource("project-2")).toBeNull();
    },
  );

  it.each(["Simulator", "x", "", 42, "future-direct-write"])(
    "reads an unknown stored source as nothing remembered (%s)",
    (source) => {
      window.localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({ "project-1": source }),
      );
      expect(readRememberedProjectSource("project-1")).toBeNull();
    },
  );

  it("does not remember an unknown source", () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    rememberProjectSource("project-1", "x");
    rememberProjectSource("project-1", "Simulator");
    expect(setItem).not.toHaveBeenCalled();
    expect(readRememberedProjectSource("project-1")).toBeNull();
  });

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
    for (let i = 0; i < 50; i += 1) {
      rememberProjectSource(`project-${i}`, "observe");
    }
    // Reading the oldest project again with the same source makes it the
    // newest, so the next new project evicts project-1 instead.
    rememberProjectSource("project-0", "observe");
    rememberProjectSource("project-50", "observe");
    const stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}");
    expect(Object.keys(stored)).toHaveLength(50);
    expect(Object.keys(stored).slice(-2)).toEqual(["project-0", "project-50"]);
    expect(readRememberedProjectSource("project-0")).toBe("observe");
    expect(readRememberedProjectSource("project-1")).toBeNull();
    expect(readRememberedProjectSource("project-2")).toBe("observe");
    expect(readRememberedProjectSource("project-50")).toBe("observe");
  });

  it("does not rewrite storage when the newest project is read again", () => {
    rememberProjectSource("project-1", "observe");
    rememberProjectSource("project-2", "demo");
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    rememberProjectSource("project-2", "demo");
    expect(setItem).not.toHaveBeenCalled();
    rememberProjectSource("project-1", "observe");
    expect(setItem).toHaveBeenCalledTimes(1);
    expect(
      Object.keys(JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}")),
    ).toEqual(["project-2", "project-1"]);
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
