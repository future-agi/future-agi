import { describe, expect, it } from "vitest";
import { anomalyStateNote } from "../anomalyModel";

const insufficient = (metricType) => ({
  threshold_type: "anomaly_detection",
  last_evaluation_state: "insufficient_history",
  metric_type: metricType,
});

describe("anomalyStateNote insufficient history", () => {
  it.each(["monthly_tokens_spent", "daily_cost"])(
    "says %s has too little history without restating the worker's rule",
    (metricType) => {
      expect(anomalyStateNote(insufficient(metricType))).toBe(
        "Last check: not enough history yet, so no alert can be sent.",
      );
    },
  );
});
