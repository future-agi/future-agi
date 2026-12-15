import { describe, expect, it } from "vitest";
import {
  barFraction,
  barScale,
  bestDir,
  bestValue,
  declaredUnit,
  directionHint,
  formatMetricValue,
  humanizeKey,
  metricTitle,
  splitRunName,
  unitCaption,
} from "../metricDisplay";

describe("metric display", () => {
  it("shows the metric's own name, else a humanized key", () => {
    expect(metricTitle({ key: "k", name: "Helpfulness" })).toBe("Helpfulness");
    expect(metricTitle({ key: "answer_correctness" })).toBe(
      "Answer correctness",
    );
    expect(metricTitle({ key: "ops:latency", label: "ops:latency" })).toBe(
      "Latency",
    );
    expect(humanizeKey("responseQuality")).toBe("Response quality");
  });

  it("formats by what the metric declares, not by the value", () => {
    const rate = { key: "a", output_type: "pass_fail" };
    const score = { key: "b", output_type: "score" };
    expect(formatMetricValue(rate, 0.95)).toBe("95.0%");
    expect(formatMetricValue(rate, 0.5)).toBe("50.0%");
    expect(formatMetricValue(score, 0.81)).toBe("0.81");
    // A score that happens to be above 1 is still shown plainly.
    expect(formatMetricValue(score, 4.2)).toBe("4.20");
    expect(formatMetricValue({ key: "latency_ms" }, 1192.95)).toBe("1.19 s");
    expect(formatMetricValue({ key: "x", unit: "ms" }, 1192.95)).toBe("1.19 s");
    expect(formatMetricValue({ key: "x", unit: "tokens" }, 1500)).toBe(
      "1,500 tok",
    );
    expect(formatMetricValue(score, null)).toBe("—");
  });

  it("shows time under a second in ms and above it in seconds, two decimals", () => {
    const t = { key: "x", unit: "ms" };
    expect(formatMetricValue(t, 780)).toBe("780 ms");
    expect(formatMetricValue(t, 999.4)).toBe("999 ms");
    expect(formatMetricValue(t, 1000)).toBe("1.00 s");
    expect(formatMetricValue(t, 1190)).toBe("1.19 s");
    expect(formatMetricValue(t, 12400)).toBe("12.40 s");
    expect(formatMetricValue(t, 125000)).toBe("125 s");
  });

  it("reads a unit the metric declares in its own name", () => {
    expect(declaredUnit({ key: "latency_ms", name: "latency_ms" })).toBe("ms");
    expect(declaredUnit({ key: "eval:1", name: "Latency (ms)" })).toBe("ms");
    expect(declaredUnit({ key: "answer_correctness" })).toBeNull();
    expect(declaredUnit({ key: "ops:latency", unit: "ms" })).toBe("ms");
  });

  it("names the unit of a column for its header", () => {
    expect(unitCaption({ output_type: "pass_fail" })).toBe("%");
    expect(unitCaption({ unit: "ms" })).toBe("ms / s");
    expect(unitCaption({ unit: "usd" })).toBe("USD");
    expect(unitCaption({ unit: "tokens" })).toBe("tokens");
    expect(unitCaption({ output_type: "score" })).toBe("score");
    expect(unitCaption({})).toBe("");
  });

  it("reads direction from higher_is_better", () => {
    expect(directionHint({ higher_is_better: false })).toBe("↓ better");
    expect(directionHint({ higher_is_better: true })).toBe("↑ better");
    expect(directionHint({ higher_is_better: null })).toBe("");
    expect(bestDir({ higher_is_better: false })).toBe("asc");
    expect(bestDir({ higher_is_better: true })).toBe("desc");
    expect(bestDir({})).toBe("desc");
  });

  it("picks the best value and bar fill by direction", () => {
    const lat = { higher_is_better: false, unit: "ms" };
    expect(bestValue(lat, [900, 700, 1200])).toBe(700);
    expect(barFraction(lat, 700, [900, 700, 1200])).toBe(1);
    expect(barFraction(lat, 1400, [700, 1400])).toBe(0.5);
    expect(barFraction({ output_type: "pass_fail" }, 0.4, [])).toBe(0.4);
    expect(barFraction({ higher_is_better: null }, 3, [1, 3])).toBeNull();
  });

  it("splits a run name into model and prompt", () => {
    expect(splitRunName("gpt-4o · concise-v2")).toEqual({
      model: "gpt-4o",
      prompt: "concise-v2",
    });
    expect(splitRunName("baseline")).toEqual({ model: "baseline", prompt: "" });
  });

  it("never shows an identifier: snake_case names read as words", () => {
    const uuid = "2ec15534-363e-4687-88e4-8a294476ec96";
    expect(metricTitle({ key: uuid, name: "answer_correctness" })).toBe(
      "Answer correctness",
    );
    expect(metricTitle({ key: "ops:latency", name: "latency_ms" })).toBe(
      "Latency",
    );
    expect(metricTitle({ key: uuid, name: "Helpfulness" })).toBe("Helpfulness");
  });

  it("shows Unknown evaluator for a bare id that has no name", () => {
    const uuid = "2ec15534-363e-4687-88e4-8a294476ec96";
    expect(metricTitle({ key: uuid })).toBe("Unknown evaluator");
    expect(metricTitle({ key: uuid, label: uuid })).toBe("Unknown evaluator");
    expect(metricTitle({ key: uuid, name: "" })).toBe("Unknown evaluator");
  });

  it("capitalises a single lowercase word", () => {
    expect(metricTitle({ key: "k", name: "helpfulness" })).toBe("Helpfulness");
    expect(metricTitle({ key: "k", name: "BLEU" })).toBe("BLEU");
  });
});

describe("barScale: each metric on its own domain", () => {
  const rate = {
    key: "eval:acc",
    output_type: "pass_fail",
    higher_is_better: true,
  };
  const score = {
    key: "eval:help",
    output_type: "score",
    higher_is_better: true,
  };
  const latency = { key: "ops:latency", unit: "ms", higher_is_better: false };

  it("draws 0.81 on a 0-1 score and 95% on a percentage at different widths", () => {
    const a = barScale(rate, 0.95, [0.95, 0.7]);
    const b = barScale(score, 0.81, [0.81, 0.76]);
    expect(a.fraction).toBeCloseTo(0.95);
    expect(b.fraction).toBeCloseTo(0.81);
    expect(a.fraction).not.toBeCloseTo(b.fraction, 1);
    expect([a.startLabel, a.endLabel]).toEqual(["0%", "100%"]);
    expect([b.startLabel, b.endLabel]).toEqual(["0.00", "1.00"]);
  });

  it("uses the range an eval declares", () => {
    const stars = { ...score, min: 1, max: 5 };
    const s = barScale(stars, 3, [3, 4]);
    expect(s.fraction).toBeCloseTo(0.5);
    expect([s.startLabel, s.endLabel]).toEqual(["1.00", "5.00"]);
  });

  it("scales latency between the worst and best run, shorter fuller", () => {
    const values = [420, 780, 1150];
    expect(barScale(latency, 420, values).fraction).toBe(1);
    expect(barScale(latency, 1150, values).fraction).toBe(0);
    expect(barScale(latency, 780, values).fraction).toBeCloseTo(0.5, 1);
    const s = barScale(latency, 780, values);
    // One unit for the whole scale: the column reaches a second, so seconds.
    expect([s.startLabel, s.endLabel]).toEqual(["Worst 1.15 s", "Best 0.42 s"]);
  });

  it("draws no bar when the board gives nothing to compare against", () => {
    expect(barScale(latency, 420, [420])).toBeNull();
    expect(barScale({ key: "x", output_type: null }, 3, [3, 4])).toBeNull();
    expect(barScale(rate, null, [0.5])).toBeNull();
  });
});
