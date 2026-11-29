import { describe, expect, it } from "vitest";

import {
  ModelHubAnnotationQueuesAgreementResponse,
  TracerCustomEvalConfigHumanAgreementResponse,
} from "src/generated/api-contracts/api.zod";

const metrics = {
  accuracy: null,
  kappa: null,
  n: 0,
  confusion_matrix: [],
  excluded: { missing_judge: 2 },
};
const report = { ...metrics, slice_by: null, slices: [] };
const slicedReport = {
  ...metrics,
  slice_by: "judge_verdict",
  slices: [{ ...metrics, value: null }],
};

const parseReport = (result) =>
  TracerCustomEvalConfigHumanAgreementResponse.parse({ status: true, result });

describe("generated human agreement contracts", () => {
  it("accepts an unavailable evaluator report as an explicit null result", () => {
    expect(parseReport(null)).toEqual({ status: true, result: null });
  });

  it("accepts an evaluator report with no comparable votes or selected slice", () => {
    expect(parseReport(report)).toEqual({ status: true, result: report });
  });

  it("accepts a slice with an unknown key and no comparable votes", () => {
    expect(parseReport(slicedReport)).toEqual({
      status: true,
      result: slicedReport,
    });
  });

  it("keeps the nullable result required", () => {
    expect(
      TracerCustomEvalConfigHumanAgreementResponse.safeParse({ status: true })
        .success,
    ).toBe(false);
  });

  it("rejects an unsupported slice dimension", () => {
    expect(
      TracerCustomEvalConfigHumanAgreementResponse.safeParse({
        status: true,
        result: { ...report, slice_by: "unsupported" },
      }).success,
    ).toBe(false);
  });

  it("preserves the null slice dimension on a queue agreement sidecar", () => {
    const result = {
      overall_agreement: 1,
      labels: {},
      annotator_pairs: [],
      judge_vs_human: {
        ...report,
        accuracy: 1,
        kappa: 1,
        n: 1,
        confusion_matrix: [{ judge: "yes", human: "yes", count: 1 }],
        evaluator_name: "Evaluator",
        overall_agreement: 1,
        total_comparisons: 1,
        labels: {},
      },
    };
    expect(
      ModelHubAnnotationQueuesAgreementResponse.parse({ status: true, result }),
    ).toEqual({ status: true, result });
  });
});
