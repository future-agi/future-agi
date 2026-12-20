import { describe, expect, it } from "vitest";

import { getAnnotationSaveFailure } from "./annotationSaveResult";

const reply = (failed, saved) => ({
  data: {
    status: true,
    result: { failed_labels: failed, success_labels: saved },
  },
});
const LABELS = [
  { id: "label-a", name: "Quality" },
  { id: "label-b", name: "Tone" },
];

describe("getAnnotationSaveFailure", () => {
  it.each([
    ["no reply", undefined, LABELS, null],
    ["every label saved", reply([], ["label-a"]), LABELS, null],
    [
      "a partial save",
      reply(["label-b"], ["label-a"]),
      LABELS,
      {
        variant: "warning",
        message: "Saved some annotations. Could not save annotations for Tone",
      },
    ],
    [
      "a full rejection",
      reply(["label-a", "label-b"], []),
      LABELS,
      {
        variant: "error",
        message: "Could not save annotations for Quality, Tone",
      },
    ],
    [
      "unknown label names",
      reply(["label-a", "label-x"], []),
      undefined,
      { variant: "error", message: "Could not save annotations for 2 labels" },
    ],
  ])("handles %s", (_case, response, labels, expected) => {
    expect(getAnnotationSaveFailure(response, labels)).toEqual(expected);
  });
});
