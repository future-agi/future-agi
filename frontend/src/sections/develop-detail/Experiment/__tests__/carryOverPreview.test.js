// Carry over unchanged rows: the review step asks the server which rows are
// unchanged (a read-only preview) instead of guessing from row totals.
import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";
import { readPreview } from "src/api/develop/experiment-create";
import { carryOverPreviewBody } from "../experimentBody";
import { carryOverState } from "../costEstimateModel";

const SOURCE = "e0e0e0e0-0000-4000-8000-000000000004";
const DATASET = "8d3c1f7e-2b6a-4c11-9d0e-5f6a7b8c9d01";
const VERSION = "9a8b7c6d-0000-4000-8000-000000000003";

const values = (over = {}) => ({
  datasetVersionId: VERSION,
  startFrom: { experimentId: SOURCE, carryOver: true, versionNumber: 1 },
  promptConfig: [],
  userEvalMetrics: [{ id: "metric-1" }],
  ...over,
});

describe("carry-over preview request", () => {
  it("posts to the read-only preview route", () => {
    expect(endpoints.develop.experiment.carryOverPreview()).toBe(
      "/model-hub/experiments/v2/carry-over-preview/",
    );
  });

  it("names the dataset, version, source, runs and evaluators", () => {
    const body = carryOverPreviewBody(values(), { datasetId: DATASET });
    expect(Object.keys(body).sort()).toEqual([
      "carry_over_from_experiment_id",
      "dataset_id",
      "dataset_version_id",
      "prompt_config",
      "user_eval_metrics",
    ]);
    expect(body).toMatchObject({
      dataset_id: DATASET,
      dataset_version_id: VERSION,
      carry_over_from_experiment_id: SOURCE,
    });
  });

  it("sends evaluators in the create body's shape (template_id), not the form's", () => {
    const body = carryOverPreviewBody(
      values({
        userEvalMetrics: [
          {
            templateId: "template-1",
            datasetEvalId: "binding-1",
            name: "Judge",
            model: "gpt-4o-mini",
            mapping: { output: "output" },
            config: { mapping: { output: "output" } },
          },
        ],
      }),
      { datasetId: DATASET },
    );
    expect(body.user_eval_metrics).toEqual([
      expect.objectContaining({
        template_id: "template-1",
        name: "Judge",
        model: "gpt-4o-mini",
      }),
    ]);
    expect(body.user_eval_metrics[0]).not.toHaveProperty("templateId");
    expect(body.user_eval_metrics[0]).not.toHaveProperty("datasetEvalId");
  });

  it("asks for nothing without a source", () => {
    expect(
      carryOverPreviewBody(values({ startFrom: null }), { datasetId: DATASET }),
    ).toBeNull();
  });
});

describe("carry-over state", () => {
  const source = { experimentId: SOURCE, versionNumber: 1 };
  it("says unchanged when the dataset version did not move", () => {
    expect(carryOverState({ source, versionNumber: 1 }).kind).toBe("unchanged");
  });
  it("checks while the server counts, then carries or says why not", () => {
    expect(carryOverState({ source, versionNumber: 2 }).kind).toBe("checking");
    expect(
      carryOverState({
        source,
        versionNumber: 2,
        preview: { carried: 3, toRun: 1 },
      }).kind,
    ).toBe("carry");
    expect(
      carryOverState({
        source,
        versionNumber: 2,
        preview: {
          carried: 0,
          toRun: 4,
          variants: [{ reason: "the model changed" }],
        },
      }),
    ).toMatchObject({ kind: "none", reason: "the model changed" });
  });
});

describe("carry-over preview answer", () => {
  const answer = (carry_over) => ({
    data: { status: true, result: { carry_over } },
  });

  it("reads the counts the server nests under carry_over", () => {
    expect(
      readPreview(
        answer({
          carried: 3,
          to_run: 1,
          variants: [{ variant_id: "v", carried: 3, to_run: 1, reason: null }],
        }),
      ),
    ).toMatchObject({ carried: 3, toRun: 1 });
  });

  it("counts rows, not rows times runs, when several runs carry", () => {
    const variants = ["a", "b"].map((id) => ({
      variant_id: id,
      carried: 3,
      to_run: 1,
      reason: null,
    }));
    expect(
      readPreview(answer({ carried: 6, to_run: 2, variants })),
    ).toMatchObject({ carried: 3, toRun: 1 });
  });

  it("carries nothing when no run can carry", () => {
    const variants = [
      {
        variant_id: "a",
        carried: 0,
        to_run: 4,
        reason: "the evaluators changed",
      },
    ];
    expect(
      readPreview(answer({ carried: 0, to_run: 4, variants })),
    ).toMatchObject({ carried: 0, toRun: 4 });
  });
});
