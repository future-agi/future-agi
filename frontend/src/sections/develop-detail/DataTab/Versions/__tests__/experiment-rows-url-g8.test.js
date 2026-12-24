// v2.1 g8 (door:run-on-rows:*): the selection and Row view doors write
// `rows=` with `new_experiment=1`, so a reload keeps the picked rows.
import { describe, expect, it } from "vitest";
import { withExperimentRows } from "../experimentRowsUrl";
import { parseRunOnRows } from "src/sections/common/RunSources/runOnRows";

describe("withExperimentRows", () => {
  it("keeps the page's keys and adds the drawer + rows", () => {
    const s = withExperimentRows("?tab=data&row=r12", ["r3", "r5", "r7"]);
    const q = parseRunOnRows(s);
    expect(q.open).toBe(true);
    expect(q.rows).toEqual(["r3", "r5", "r7"]);
    expect(new URLSearchParams(s).get("tab")).toBe("data");
  });
  const rowIds = (length) =>
    Array.from(
      { length },
      (_, n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
    );
  // nginx answers 414 to a request line over one 8 KiB buffer.
  const requestLine = (s) =>
    `GET /dashboard/develop/${rowIds(1)[0]}${s} HTTP/1.1`.length;

  it.each([151, 208, 500, 600, 50_000])(
    "names %i rows only in a URL the server accepts, and never drops them",
    (count) => {
      const ids = rowIds(count);
      const s = withExperimentRows("?tab=data&rows=a,b", ids);
      const q = parseRunOnRows(s);
      expect(requestLine(s)).toBeLessThan(8000);
      expect(q.open).toBe(true);
      // No rows at all would mean every row of the dataset after a reload.
      expect(q.rows).toEqual(count === 151 ? ids : "selection");
    },
  );
  it("counts the page's other keys too", () => {
    const filters = "x".repeat(3000);
    const s = withExperimentRows(`?filters=${filters}`, rowIds(151));
    expect(parseRunOnRows(s).rows).toBe("selection");
    expect(new URLSearchParams(s).get("filters")).toBe(filters);
    expect(requestLine(s)).toBeLessThan(8000);
  });
  it("no rows drops a stale rows key", () => {
    const s = withExperimentRows("?rows=a,b", []);
    expect(new URLSearchParams(s).get("rows")).toBeNull();
  });
});
