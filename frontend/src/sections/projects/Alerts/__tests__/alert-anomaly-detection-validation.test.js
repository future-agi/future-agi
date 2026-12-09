import { describe, expect, it } from "vitest";

import { alertDefinitionOptions, alertTypes } from "../common";
import {
  ALERT_CONFIG_DEFAULTS,
  AlertConfigValidationSchema,
} from "../components/validation";

const anomalyValues = (overrides = {}) => ({
  name: "Cost spike",
  metric_type: "daily_cost",
  alert_frequency: 60,
  threshold_type: "anomaly_detection",
  threshold_operator: "greater_than",
  anomaly_std_multiplier: 3,
  anomaly_history_periods: 7,
  notification: { method: "email", emails: ["oncall@example.test"] },
  ...overrides,
});

const issuePaths = (values) => {
  const result = AlertConfigValidationSchema.safeParse(values);
  return result.success ? [] : result.error.issues.map((i) => i.path.join("."));
};

const flatOptions = (groups) => groups.flatMap((g) => g.options ?? [g]);

describe("anomaly detection in the alert form", () => {
  it("offers the method and the daily cost metric", () => {
    expect(alertDefinitionOptions.map((o) => o.value)).toContain(
      "anomaly_detection",
    );
    expect(flatOptions(alertTypes).map((o) => o.value)).toContain("daily_cost");
  });

  it("defaults to 3 standard deviations over 7 periods", () => {
    expect(ALERT_CONFIG_DEFAULTS.anomaly_std_multiplier).toBe(3);
    expect(ALERT_CONFIG_DEFAULTS.anomaly_history_periods).toBe(7);
  });

  it("accepts an anomaly alert with no threshold levels", () => {
    expect(issuePaths(anomalyValues())).toEqual([]);
  });

  it.each([0, -1, 0.05, 51, "abc", ""])(
    "rejects a multiplier of %s",
    (value) => {
      expect(
        issuePaths(anomalyValues({ anomaly_std_multiplier: value })),
      ).toContain("anomaly_std_multiplier");
    },
  );

  it.each([0, 2, 91, 3.5, "x", ""])(
    "rejects %s periods of history",
    (value) => {
      expect(
        issuePaths(anomalyValues({ anomaly_history_periods: value })),
      ).toContain("anomaly_history_periods");
    },
  );

  it.each([
    [0.5, 3],
    [3, 7],
    [50, 90],
  ])("accepts k=%s over %s periods", (k, periods) => {
    expect(
      issuePaths(
        anomalyValues({
          anomaly_std_multiplier: k,
          anomaly_history_periods: periods,
        }),
      ),
    ).toEqual([]);
  });

  it("does not ask for the settings on a static alert", () => {
    const values = anomalyValues({
      threshold_type: "static",
      critical_threshold_value: 20,
      warning_threshold_value: 10,
      anomaly_std_multiplier: undefined,
      anomaly_history_periods: undefined,
    });
    expect(issuePaths(values)).toEqual([]);
  });
});
