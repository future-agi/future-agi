import { describe, expect, it } from "vitest";

import { buildRadarData } from "../radarData";

// A template total is null when nothing was graded. The radar draws it as 0,
// on the single-run series as on the compare series.
const templates = [
  { name: "Empty score", output_type: "score", total_avg: null },
  { name: "Empty gate", output_type: "Pass/Fail", total_pass_rate: null },
  { name: "Mood", output_type: "choices", total_choices_avg: null },
  { name: "Accuracy", output_type: "score", total_avg: 62.5 },
  { name: "Gate", output_type: "Pass/Fail", total_pass_rate: 40 },
];

describe("buildRadarData", () => {
  it("draws a null single-run total as 0 and keeps numbers and label order", () => {
    expect(
      buildRadarData({ data: {}, graphData: templates, isCompare: false }),
    ).toEqual({
      label: ["Empty score", "Empty gate", "Accuracy", "Gate"],
      data: [{ value: [0, 0, 62.5, 40] }],
    });
  });

  it("keeps the compare series mapping a missing total to 0", () => {
    const data = { first: templates, second: templates.slice(3) };

    expect(buildRadarData({ data, graphData: [], isCompare: true })).toEqual({
      "Empty score": [
        { datasetId: "first", name: "Empty score", datasetIndex: 0, average: 0 },
      ],
      "Empty gate": [
        { datasetId: "first", name: "Empty gate", datasetIndex: 0, average: 0 },
      ],
      Accuracy: [
        { datasetId: "first", name: "Accuracy", datasetIndex: 0, average: 62.5 },
        {
          datasetId: "second",
          name: "Accuracy",
          datasetIndex: 1,
          average: 62.5,
        },
      ],
      Gate: [
        { datasetId: "first", name: "Gate", datasetIndex: 0, average: 40 },
        { datasetId: "second", name: "Gate", datasetIndex: 1, average: 40 },
      ],
    });
  });
});
