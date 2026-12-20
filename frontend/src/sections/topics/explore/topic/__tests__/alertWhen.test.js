import { describe, expect, it } from "vitest";
import { alertWhen } from "../topicPageModel";

// An alert's When line words the crossing by the measure's direction.
describe("alertWhen", () => {
  it("reads back above for a rate where higher is better", () => {
    expect(
      alertWhen(
        { kind: "measure_above", measure: "resolution_rate", threshold: 0.9 },
        "Resolution rate",
      ),
    ).toBe("Resolution rate back above 90%");
    expect(
      alertWhen(
        { kind: "measure_below", measure: "resolution_rate", threshold: 0.7 },
        "Resolution rate",
      ),
    ).toBe("Resolution rate below 70%");
  });

  it("reads rises above for a rate where higher is worse", () => {
    expect(
      alertWhen(
        { kind: "measure_above", measure: "ended_badly", threshold: 0.35 },
        "Ended badly",
      ),
    ).toBe("Ended badly rises above 35%");
    expect(
      alertWhen(
        { kind: "measure_below", measure: "ended_badly", threshold: 0.2 },
        "Ended badly",
      ),
    ).toBe("Ended badly back below 20%");
  });

  it("words a count goal alert in units a day", () => {
    expect(
      alertWhen(
        { kind: "volume_below", measure: "topic_volume", threshold: 650 },
        "Topic volume",
        "sessions",
      ),
    ).toBe("back under 650 sessions a day");
  });
});
