import { describe, expect, it } from "vitest";
import { savedViewStorageKeys } from "../savedViewStorage";

describe("identity-scoped saved view preferences", () => {
  it("isolates users and workspaces without reading legacy keys", () => {
    expect(savedViewStorageKeys("u", "w", "p")).toEqual({
      display: "observe-display-u-w-p",
      filters: "observe-filters-u-w-p",
    });
    expect(savedViewStorageKeys("b", "w", "p").display).not.toBe(
      savedViewStorageKeys("u", "w", "p").display,
    );
    expect(savedViewStorageKeys("u", "w2", "p").display).not.toBe(
      savedViewStorageKeys("u", "w", "p").display,
    );
  });
  it.each([
    [null, "w"],
    ["u", null],
  ])("has no storage keys before identity resolves", (user, workspace) => {
    expect(savedViewStorageKeys(user, workspace, "p")).toEqual({
      display: null,
      filters: null,
    });
  });

  it("namespaces keys by optional list name without colliding with trace keys", () => {
    expect(savedViewStorageKeys("u", "w", "p", null, "sessions")).toEqual({
      display: "observe-sessions-display-u-w-p",
      filters: "observe-sessions-filters-u-w-p",
    });
    expect(savedViewStorageKeys("u", "w", null, "alice", "sessions")).toEqual({
      display: "user-sessions-display-u-w-alice",
      filters: "user-sessions-filters-u-w-alice",
    });
    expect(savedViewStorageKeys("u", "w", "workspace", null, "users")).toEqual({
      display: "observe-users-display-u-w-workspace",
      filters: "observe-users-filters-u-w-workspace",
    });
    expect(
      savedViewStorageKeys("b", "w", "p", null, "sessions").display,
    ).not.toBe(savedViewStorageKeys("u", "w", "p", null, "sessions").display);
    expect(
      savedViewStorageKeys("u", "w2", "p", null, "sessions").display,
    ).not.toBe(savedViewStorageKeys("u", "w", "p", null, "sessions").display);
  });
});
