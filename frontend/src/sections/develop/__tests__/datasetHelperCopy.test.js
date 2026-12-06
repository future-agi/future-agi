import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const read = (path) => readFileSync(path, "utf8");

const HELPER_COPY =
  "Datasets can be used for prompt experimentation, evaluation, and fine-tuning.";

// Each SDK/API dialog shows the dataset helper line; [file, expected count].
const FILES = [
  ["src/sections/develop/AddDatasetDrawer/AddSDKModal.jsx", 2],
  ["src/sections/develop/AddRowDrawer/AddSDKModal.jsx", 1],
  ["src/sections/develop-detail/DataTab/AddRowData.jsx", 2],
];

describe("dataset helper copy", () => {
  it.each(FILES)("%s shows the corrected helper text", (path, count) => {
    const source = read(path);
    expect(source.split(HELPER_COPY).length - 1).toBe(count);
  });

  it.each(FILES)("%s has no ungrammatical helper text left", (path) => {
    const source = read(path);
    expect(source).not.toContain("can be used to for");
    expect(source).not.toContain("fine - tuning");
  });
});
