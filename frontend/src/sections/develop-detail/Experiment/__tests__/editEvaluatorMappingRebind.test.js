import { describe, expect, it } from "vitest";
import { experimentBodyOfValues } from "../experimentBody";
import { withSourceBoundEvaluators } from "../experimentFormValues";
import copiedMapping from "./copiedEvaluatorMapping.json";

const evaluator = (mapping) => ({
  id: "10000000-0000-4000-8000-000000000011",
  template_id: "10000000-0000-4000-8000-000000000006",
  name: "Saved judge",
  mapping,
  config: { mapping, run_config: { pass_threshold: 0.75 } },
});

describe("edit-mode evaluator mappings", () => {
  it("resolve snapshot column ids to the source dataset columns", () => {
    const values = {
      name: "Saved experiment",
      userEvalMetrics: [evaluator(copiedMapping.snapshot_mapping)],
    };
    const detail = { source_column_ids: copiedMapping.source_column_ids };
    const before = structuredClone(values);
    const next = withSourceBoundEvaluators(values, detail);
    expect(next.name).toBe("Saved experiment");
    expect(next.userEvalMetrics[0].config.mapping).toEqual(
      copiedMapping.source_mapping,
    );
    expect(next.userEvalMetrics[0].config.run_config).toEqual({
      pass_threshold: 0.75,
    });
    expect(values).toEqual(before);
  });

  it("comes with the expected-answers column, so the form shows the choice", () => {
    const [[copied, source]] = Object.entries(copiedMapping.source_column_ids);
    const detail = { source_column_ids: copiedMapping.source_column_ids };
    const columnOf = (columnId) =>
      withSourceBoundEvaluators({ columnId }, detail).columnId;
    expect(columnOf(copied)).toBe(source);
    // Already the dataset's, chosen as None, or removed from the dataset.
    expect(columnOf(source)).toBe(source);
    expect(columnOf(null)).toBeNull();
    expect(columnOf("gone")).toBe("gone");
    expect(withSourceBoundEvaluators({}, detail)).not.toHaveProperty(
      "columnId",
    );
  });

  it("sends the chosen column on save, and None when it was cleared", () => {
    const body = (columnId) =>
      experimentBodyOfValues(
        { name: "Saved", experimentType: "llm", promptConfig: [], columnId },
        { datasetId: "ds-1", isEditing: true },
      );
    expect(body("c-1")).toMatchObject({ column_id: "c-1" });
    expect(body(null)).toMatchObject({ column_id: null });
    expect(body(undefined)).not.toHaveProperty("column_id");
  });

  it("are left alone when the experiment has no snapshot columns", () => {
    const values = {
      userEvalMetrics: [evaluator(copiedMapping.snapshot_mapping)],
    };
    expect(
      withSourceBoundEvaluators(values, {}).userEvalMetrics[0].config.mapping,
    ).toEqual(copiedMapping.snapshot_mapping);
  });
});
