// A composite evaluation's child weights, set in the wizard, reach the create
// body where the server reads them: beside `config`, not only inside it.
import { describe, expect, it } from "vitest";
import { experimentBody } from "../experimentBody";
import { emptyExperimentValues } from "../experimentFormValues";
import {
  experimentEvaluatorEntry,
  getNewExperimentValidationSchema,
} from "../schema";
import { carryOverPreviewBody, wireExperimentBody } from "../serverBody";

const DATASET = "8d3c1f7e-2b6a-4c11-9d0e-5f6a7b8c9d01";
const TEMPLATE = "1b2c3d4e-0000-4000-8000-000000000009";
const WEIGHTS = {
  "1b2c3d4e-0000-4000-8000-0000000000a1": 0.8,
  "1b2c3d4e-0000-4000-8000-0000000000a2": 0.2,
};
const card = (over = {}) => ({
  templateId: TEMPLATE,
  name: "Quality",
  config: { mapping: {} },
  ...over,
});
const values = (evalItem) => ({
  ...emptyExperimentValues(),
  name: "Weighted",
  promptConfig: [
    {
      experimentType: "llm",
      targetType: "prompt",
      promptId: "1b2c3d4e-0000-4000-8000-000000000001",
      promptVersion: "1b2c3d4e-0000-4000-8000-000000000002",
      model: [{ value: "gpt-4o-mini", providers: "openai" }],
      modelParams: {},
      configuration: { toolChoice: "auto", tools: [] },
      variables: [],
      variableMapping: {},
    },
  ],
  userEvalMetrics: [evalItem],
});

describe("composite weights of an experiment evaluation", () => {
  it.each([
    ["the card", { compositeWeightOverrides: WEIGHTS }],
    ["a saved evaluation", { composite_weight_overrides: WEIGHTS }],
    [
      "the card's config",
      { config: { mapping: {}, composite_weight_overrides: WEIGHTS } },
    ],
  ])("forwards the weights of %s", (_, over) => {
    expect(experimentEvaluatorEntry(card(over))).toMatchObject({
      template_id: TEMPLATE,
      composite_weight_overrides: WEIGHTS,
    });
  });

  it("names no weights when none are set", () => {
    [{}, { compositeWeightOverrides: null }].forEach((over) =>
      expect(experimentEvaluatorEntry(card(over))).not.toHaveProperty(
        "composite_weight_overrides",
      ),
    );
  });

  it("sends the weights in the create body and the carry-over preview", () => {
    const form = values(card({ compositeWeightOverrides: WEIGHTS }));
    const data = getNewExperimentValidationSchema([]).parse(form);
    const body = experimentBody(data, form, { datasetId: DATASET });
    const wire = wireExperimentBody(body, { columns: [] }, false);
    const preview = carryOverPreviewBody(
      { ...form, startFrom: { experimentId: "exp-1" } },
      { datasetId: DATASET },
    );
    [body, wire.body, preview].forEach((sent) =>
      expect(sent.user_eval_metrics[0].composite_weight_overrides).toEqual(
        WEIGHTS,
      ),
    );
  });
});
