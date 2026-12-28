import { describe, expect, it } from "vitest";
import { anomalyStateNote } from "../anomalyModel";

const insufficient = (metricType) => ({
  threshold_type: "anomaly_detection",
  last_evaluation_state: "insufficient_history",
  metric_type: metricType,
});

describe("anomalyStateNote insufficient history", () => {
  it("asks a monthly monitor for 30 past days of data", () => {
    const note = anomalyStateNote(insufficient("monthly_tokens_spent"));
    expect(note).toContain("At least 30 past days of data are needed");
    expect(note).not.toContain("evaluation periods");
  });

  it("asks other monitors for 3 past evaluation periods", () => {
    const note = anomalyStateNote(insufficient("daily_cost"));
    expect(note).toContain(
      "At least 3 past evaluation periods with data are needed",
    );
  });
});
