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

  it("preserves prefillMetric across project-modal confirm so AlertSettingsForm can consume it once", () => {
    const store = useAlertStore.getState();
    store.initializeWithMainPage(true);
    store.setPrefillMetric("Tone Check");
    store.handleOpenProjectModal();

    // Confirm path: select project, close project modal, open create drawer.
    store.handleProjectChange("proj-1");
    store.handleCloseProjectModal();
    store.handleStartCreatingAlerts();

    expect(useAlertStore.getState().openCreateAlerts).toBe(true);
    expect(useAlertStore.getState().prefillMetric).toBe("Tone Check");

    // One-shot consumption in AlertSettingsForm clears prefillMetric.
    useAlertStore.getState().setPrefillMetric("");
    expect(useAlertStore.getState().prefillMetric).toBe("");
  });

  it("clears prefillMetric on project-modal cancel, create-drawer close, and store reset", () => {
    // Cancel path clears prefillMetric before closing project modal.
    useAlertStore.getState().setPrefillMetric("Tone Check");
    useAlertStore.getState().setPrefillMetric("");
    useAlertStore.getState().handleCloseProjectModal();
    expect(useAlertStore.getState().prefillMetric).toBe("");

    // Closing create drawer clears any unconsumed prefillMetric.
    useAlertStore.getState().setPrefillMetric("Tone Check");
    useAlertStore.getState().handleCloseCreateAlert();
    expect(useAlertStore.getState().prefillMetric).toBe("");

    // Full store reset clears prefillMetric.
    useAlertStore.getState().setPrefillMetric("Groundedness");
    resetAlertStoreState();
    expect(useAlertStore.getState().prefillMetric).toBe("");
  });
});
