import { describe, expect, it } from "vitest";
import {
  FEEL_SHARES,
  averageAt,
  feelRows,
  feelShareOf,
  feelHow,
  feelPool,
  feelShareOptions,
  feelSortId,
  feelSorts,
  feelingTotals,
} from "../feelModel";

// How users feel, by request: the top bar, the rows and their call-outs, as
// overview.js:2085-2128 draws them.

const [FRUSTRATED, SATISFIED, CONFUSED] = FEEL_SHARES;
const request = (id, value, feelings, sessions = 100) => ({
  id,
  name: id,
  sessions,
  feelings,
  measure: { value },
});

describe("the feel picture's model", () => {
  it("reads Frustrated share unless the address asks for another share", () => {
    expect(feelShareOf(null)).toBe(FRUSTRATED);
    expect(feelShareOf("resolution_rate")).toBe(FRUSTRATED);
    expect(feelShareOf("satisfied_share")).toBe(SATISFIED);
  });

  it("names the shares in the project's words where the catalog has them", () => {
    const options = feelShareOptions({
      groups: [
        {
          items: [
            {
              id: "frustrated_share",
              label: "Frustrated share",
              hint: "Share of these calls where the caller ended frustrated",
            },
          ],
        },
      ],
    });
    expect(options.map((option) => option.id)).toEqual([
      "frustrated_share",
      "satisfied_share",
      "confused_share",
    ]);
    expect(options[0].detail).toBe(
      "Share of these calls where the caller ended frustrated",
    );
    expect(options[1].detail).toBe("Share where the user ended satisfied");
  });

  it("splits every session by feeling, each opening its feel topic", () => {
    const totals = feelingTotals(
      { satisfied: 6, neutral: 2, confused: 1, frustrated: 1 },
      [{ id: "f1", name: "Frustrated" }],
    );
    expect(totals.total).toBe(10);
    expect(totals.parts.map((part) => [part.id, part.share])).toEqual([
      ["satisfied", 0.6],
      ["neutral", 0.2],
      ["confused", 0.1],
      ["frustrated", 0.1],
    ]);
    expect(totals.parts[3].topic).toEqual({ id: "f1", name: "Frustrated" });
    expect(totals.parts[0].topic).toBeNull();
  });

  it("calls out a request 5 points or more past the average, the wrong way", () => {
    const feelings = {
      satisfied: 50,
      neutral: 20,
      confused: 5,
      frustrated: 25,
    };
    const rows = feelRows(
      [
        request("refunds", 0.25, feelings),
        request("track", 0.21, feelings),
        request("idle", 0.5, feelings, 0),
      ],
      FRUSTRATED,
      0.2,
    );
    // A request with no sessions in scope is left out.
    expect(rows.map((row) => row.topic.id)).toEqual(["refunds", "track"]);
    expect(rows.map((row) => row.callOut)).toEqual([5, null]);
    expect(rows[0].parts.map((part) => part.share)).toEqual([
      0.5, 0.2, 0.05, 0.25,
    ]);
    // Satisfied is called out below the average.
    const satisfied = feelRows(
      [request("refunds", 0.4, feelings), request("track", 0.7, feelings)],
      SATISFIED,
      0.6,
    );
    expect(satisfied.map((row) => row.callOut)).toEqual([20, null]);
  });

  it("puts the catch-all Other last", () => {
    const rows = feelRows(
      [request("other", 0.4, {}), request("refunds", 0.2, {})],
      FRUSTRATED,
      0.2,
    );
    expect(rows.map((row) => row.topic.id)).toEqual(["refunds", "other"]);
  });

  it("never calls out the sessions in no request", () => {
    const rest = { ...request("other", 0.4, {}), is_other: true };
    const [row] = feelRows([rest], FRUSTRATED, 0.2);
    expect(row.value).toBe(0.4);
    expect(row.callOut).toBeNull();
  });

  it("draws the average where the share sits on the bar", () => {
    expect(averageAt(FRUSTRATED, 0.2)).toBeCloseTo(0.8);
    expect(averageAt(SATISFIED, 0.6)).toBeCloseTo(0.6);
    expect(averageAt(CONFUSED, 0.1)).toBeNull();
    expect(averageAt(FRUSTRATED, null)).toBeNull();
  });
});

// QA: the Sort menu offered outcome sorts that did nothing on the picture,
// and the heading said "Highest satisfied share first (lowest for
// Satisfied)" and named a dashed line Confused share never draws.
describe("the feel picture's sort and heading", () => {
  it("offers only the sorts the picture draws", () => {
    expect(feelSorts(FRUSTRATED).map((s) => s.label)).toEqual([
      "Highest frustrated share",
      "Most sessions",
      "Name A–Z",
    ]);
    expect(feelSorts(SATISFIED, "calls").map((s) => s.label)).toEqual([
      "Lowest satisfied share",
      "Most calls",
      "Name A–Z",
    ]);
    expect(feelSortId(undefined)).toBe("measure");
    expect(feelSortId("unresolved")).toBe("measure");
    expect(feelSortId("sessions")).toBe("sessions");
    expect(feelSortId("name")).toBe("name");
  });

  it("names the sort in use and the dashed line only where it is drawn", () => {
    const satisfied = feelHow(SATISFIED, "measure", 0.52);
    expect(satisfied).toContain("Lowest satisfied share first.");
    expect(satisfied).not.toContain("Highest");
    expect(satisfied).toContain(
      "The dashed line is the average across all sessions (52% satisfied).",
    );
    const confused = feelHow(CONFUSED, "measure", 0.1);
    expect(confused).toContain("Highest confused share first.");
    expect(confused).not.toContain("dashed");
    expect(confused).toContain("Across all sessions, 10% ended confused.");
    expect(feelHow(FRUSTRATED, "sessions", 0.13)).toContain(
      "Most sessions first.",
    );
    expect(feelHow(FRUSTRATED, "name", 0.13)).toContain("A to Z.");
  });

  it("says a feeling comes from the user's words and Neutral is none", () => {
    const how = feelHow(FRUSTRATED, "measure", 0.13);
    expect(how).toContain(
      "Feelings are read from the user's own words only; Neutral means they showed none.",
    );
    expect(how).not.toContain("behaviour");
  });

  it("names the sessions an average is of when some have no feeling", () => {
    expect(feelPool(506, 506, "calls")).toEqual({
      label: "All 506 calls",
      words: "all calls",
    });
    expect(feelPool(506, undefined).label).toBe("All 506 sessions");
    const some = feelPool(506, 1024);
    expect(some.label).toBe("506 of 1,024 sessions with a feeling");
    expect(
      feelHow(FRUSTRATED, "measure", 0.12, "sessions", some.words),
    ).toContain(
      "The dashed line is the average across the sessions with a feeling (12% frustrated).",
    );
  });
});
