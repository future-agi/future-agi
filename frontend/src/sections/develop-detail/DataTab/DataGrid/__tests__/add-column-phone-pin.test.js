import { afterEach, describe, expect, it, vi } from "vitest";
import { ADD_COLUMN_COL_ID, addColumnDef } from "../AddColumnHeader";

// OME-146 item 13: on a phone the `+` column must scroll with the grid
// (no pinned-right block), so the last data column peeks at the edge and
// cues a sideways scroll. At sm and up it stays pinned right.
const stubWidth = (width) =>
  vi.stubGlobal("matchMedia", (query) => {
    const min = Number(/min-width:\s*(\d+)/.exec(query)?.[1] ?? 0);
    return {
      matches: width >= min,
      media: query,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    };
  });

afterEach(() => vi.unstubAllGlobals());

describe("Add column header pin by width", () => {
  it("is not pinned right at 390 px", () => {
    stubWidth(390);
    const def = addColumnDef("ds-1");
    expect(def.colId).toBe(ADD_COLUMN_COL_ID);
    expect(def.pinned).toBeNull();
    expect(def.lockPosition).toBe("right");
  });

  it("is not pinned right at 599 px", () => {
    stubWidth(599);
    expect(addColumnDef("ds-1").pinned).toBeNull();
  });

  it("stays pinned right at 600 px (sm) and wider", () => {
    stubWidth(600);
    expect(addColumnDef("ds-1").pinned).toBe("right");
    stubWidth(1440);
    const def = addColumnDef("ds-1");
    expect(def.pinned).toBe("right");
    expect(def.lockPinned).toBe(true);
    expect(def.headerComponentParams).toEqual({ datasetId: "ds-1" });
  });

  it("keeps the right pin when the width cannot be read", () => {
    vi.stubGlobal("matchMedia", undefined);
    expect(addColumnDef("ds-1").pinned).toBe("right");
  });
});
