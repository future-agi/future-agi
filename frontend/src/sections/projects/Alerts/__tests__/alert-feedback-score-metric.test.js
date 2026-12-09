import { describe, expect, it } from "vitest";

import { alertTypes, getAlertFilterValue, scoreSourceFilter } from "../common";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
  switchClearsMetric,
} from "../components/validation";

const feedbackValues = (overrides = {}) => ({
  name: "Helpfulness drop",
  metric_type: "annotation_score",
  metric: "7d3c0d5e-2f4b-4c39-9d43-3c0a51d6b001",
  score_source: "all",
  alert_frequency: 60,
  threshold_type: "static",
  threshold_operator: "less_than",
  critical_threshold_value: 50,
  warning_threshold_value: 70,
  notification: { method: "email", emails: ["oncall@example.test"] },
  ...overrides,
});

const issuePaths = (values) => {
  const result = AlertConfigValidationSchema.safeParse(values);
  return result.success ? [] : result.error.issues.map((i) => i.path.join("."));
};

const flatOptions = (groups) => groups.flatMap((g) => g.options ?? [g]);

describe("feedback score alerts", () => {
  it("lists the Feedback score metric", () => {
    expect(flatOptions(alertTypes)).toContainEqual({
      label: "Feedback score",
      value: "annotation_score",
    });
  });

  it("accepts a feedback score alert with a label", () => {
    expect(issuePaths(feedbackValues())).toEqual([]);
  });

  it.each([undefined, ""])("refuses to save without a label (%s)", (metric) => {
    expect(issuePaths(feedbackValues({ metric }))).toContain("metric");
  });

  // An eval id left in the field would pass the label check and reach the
  // server as a label (and a label id as an eval), so a switch onto or off
  // either picker clears it.
  it.each([
    ["evaluation_metrics", "annotation_score", true],
    ["annotation_score", "evaluation_metrics", true],
    ["annotation_score", "count_of_errors", true],
    ["count_of_errors", "annotation_score", true],
    ["annotation_score", "annotation_score", false],
    ["count_of_errors", "token_usage", false],
  ])("switching %s to %s clears the metric: %s", (from, to, clears) => {
    expect(switchClearsMetric(from, to)).toBe(clears);
  });

  it("saves a source filter only for one source", () => {
    expect(scoreSourceFilter("all")).toEqual({});
    expect(scoreSourceFilter(undefined)).toEqual({});
    expect(scoreSourceFilter("end_user")).toEqual({ score_source: "end_user" });
  });

  it("opens a saved alert with its source and names it as a filter", () => {
    const saved = {
      id: "a1",
      metric_type: "annotation_score",
      filters: { score_source: "end_user" },
    };
    expect(getDefaultAlertConfigValues(saved).score_source).toBe("end_user");
    expect(getDefaultAlertConfigValues({}).score_source).toBe("all");
    expect(getAlertFilterValue(saved)).toEqual(["Source is End users"]);
  });
});
