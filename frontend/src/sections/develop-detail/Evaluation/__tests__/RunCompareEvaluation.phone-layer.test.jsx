import React from "react";
import { cleanup, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("../CompareEvaluationListPage", () => ({ default: () => null }));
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

const { default: RunCompareEvaluation } = await import(
  "../RunCompareEvaluation"
);

afterEach(cleanup);

describe("compare datasets run evaluation drawer on a phone", () => {
  // It opens docked (persistent), in the page rather than in a modal layer,
  // so its own layer must clear the 48px top bar (theme appBar, 1100).
  it("opens above the app top bar below md and keeps its layer from md up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RunCompareEvaluation open onClose={() => {}} datasetId="ds-1" />
      </QueryClientProvider>,
    );
    const rules = rulesOf(document.querySelector(".MuiDrawer-paper"));
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("2");
  });
});
