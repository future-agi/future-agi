import { beforeEach, describe, expect, it } from "vitest";
import { matchPrefillEvaluation } from "../components/AlertSettingsForm";
import {
  resetAlertStoreState,
  useAlertStore,
} from "../store/useAlertStore";

describe("matchPrefillEvaluation", () => {
  const evaluations = [
    { id: "eval-cfg-1", name: "Tone Check" },
    {
      id: "eval-cfg-2",
      name: "Groundedness",
      eval_template_name: "Faithfulness",
    },
  ];

  it("matches by exact evaluation id first", () => {
    expect(matchPrefillEvaluation(evaluations, "eval-cfg-2")).toEqual(
      evaluations[1],
    );
  });

  it("matches by case-insensitive evaluation or template name", () => {
    expect(matchPrefillEvaluation(evaluations, "  tone check ")).toEqual(
      evaluations[0],
    );
    expect(matchPrefillEvaluation(evaluations, "faithfulness")).toEqual(
      evaluations[1],
    );
  });

  it("returns null when no evaluation matches", () => {
    expect(matchPrefillEvaluation(evaluations, "Missing Eval")).toBeNull();
    expect(matchPrefillEvaluation([], "Tone Check")).toBeNull();
  });
});

describe("useAlertStore prefillMetric lifecycle", () => {
  beforeEach(() => {
    resetAlertStoreState();
  });

  it("stores prefillMetric and clears it when closing create drawer or resetting", () => {
    useAlertStore.getState().setPrefillMetric("Tone Check");
    expect(useAlertStore.getState().prefillMetric).toBe("Tone Check");

    useAlertStore.getState().handleCloseCreateAlert();
    expect(useAlertStore.getState().prefillMetric).toBe("");

    useAlertStore.getState().setPrefillMetric("Groundedness");
    resetAlertStoreState();
    expect(useAlertStore.getState().prefillMetric).toBe("");
  });
});
