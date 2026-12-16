// Regression tests for the experiment snake_case hotfix: Data tab diff-mode
// eligibility (shouldShowDiffModeButton).
import { describe, expect, it } from "vitest";
import {
  experimentDetailAgent,
  experimentDetailLlm,
} from "./experiment-snake-case.fixtures";
import { shouldShowDiffModeButton } from "../ExperimentData/Common";

describe("Data tab diff-mode eligibility reads the experiment detail's snake_case keys", () => {
  it("D3: offers Show Diff for an LLM experiment with a baseline column and string output", () => {
    expect(shouldShowDiffModeButton(experimentDetailLlm)).toBe(true);
    expect(shouldShowDiffModeButton(experimentDetailAgent)).toBe(true);
    expect(
      shouldShowDiffModeButton({ ...experimentDetailLlm, column_id: null }),
    ).toBe(false);
    expect(
      shouldShowDiffModeButton({
        ...experimentDetailLlm,
        prompt_configs: experimentDetailLlm.prompt_configs.map((c) => ({
          ...c,
          output_format: "json",
        })),
      }),
    ).toBe(false);
  });
});
