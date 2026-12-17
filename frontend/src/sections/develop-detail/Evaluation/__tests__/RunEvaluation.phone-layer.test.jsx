import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("../EvaluationListPage", () => ({ default: () => null }));
vi.mock("../../Common/EvaluationType/EvaluationTypes", () => ({
  default: () => null,
}));
vi.mock(
  "../../Common/ConfiguredEvaluationType/ConfiguredEvaluationType",
  () => ({ default: () => null }),
);
vi.mock("../../Common/EvaluationConfigure/EvaluationConfigureForm", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-dialog/confirm-dialog", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetJsonColumnSchema: () => ({ data: {} }),
}));

const { default: RunEvaluation } = await import("../RunEvaluation");

afterEach(cleanup);

describe("run evaluation drawer on a phone", () => {
  it("opens above the app top bar below md and keeps its layer from md up", () => {
    render(<RunEvaluation open onClose={() => {}} datasetId="ds-1" />);
    const paper = document.querySelector(".MuiDrawer-paper");
    const rules = rulesOf(paper);
    // The 48px top bar sits at the theme's appBar layer (1100).
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("2");
  });
});
