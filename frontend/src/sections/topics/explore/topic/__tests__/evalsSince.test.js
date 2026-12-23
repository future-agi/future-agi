import { describe, expect, it } from "vitest";
import { evalsSince } from "../topicPageModel";

// explore.js t2Card: a topic page's "Did your evals notice?" answer ends on
// the release users stepped down on when the eval missed it ("Resolved 61% ·
// eval 89% · since Prompt v2.4").

const DAYS = Array.from(
  { length: 14 },
  (_, i) => `2026-12-${String(i + 1).padStart(2, "0")}`,
);
// Users at `before` for Dec 1–7 and `after` from Dec 8; the eval steady.
const stepped = (before, after, evalRate) =>
  DAYS.map((date, i) => ({
    date,
    outcome: i < 7 ? before : after,
    eval: evalRate,
  }));
const RELEASE = {
  id: "r1",
  name: "Prompt v2.4",
  t: Date.parse("2026-12-07T23:59:00Z"),
};

describe("the release a topic's eval answer names", () => {
  it("is the one users stepped down on, when the eval missed it", () => {
    const lead = { chip: "eval_missed", series: stepped(0.92, 0.6, 0.89) };
    expect(evalsSince(lead, [RELEASE])).toBe("Prompt v2.4");
  });

  it("is none when users held steady across the release", () => {
    const lead = { chip: "eval_missed", series: stepped(0.62, 0.6, 0.89) };
    expect(evalsSince(lead, [RELEASE])).toBeNull();
  });

  it("is none when the eval tracks users, or with no release", () => {
    const series = stepped(0.92, 0.6, 0.6);
    expect(evalsSince({ chip: "both_low", series }, [RELEASE])).toBeNull();
    expect(evalsSince({ chip: null, series }, [RELEASE])).toBeNull();
    expect(evalsSince({ chip: "eval_missed", series }, [])).toBeNull();
    expect(evalsSince(undefined, [RELEASE])).toBeNull();
  });
});
