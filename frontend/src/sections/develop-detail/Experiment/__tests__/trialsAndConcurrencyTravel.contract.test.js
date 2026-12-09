// Trials and max concurrency reach the create call as the New experiment wizard
// builds them, and Run is not blocked when set within range.
import { afterEach, describe, expect, it } from "vitest";
import { unknownFields } from "src/api/contracts/strictBody";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { experimentBodyOfValues } from "../experimentBody";
import {
  emptyExperimentValues,
  valuesFromExperiment,
} from "../experimentFormValues";
import { wireExperimentBody } from "../serverBody";

const DATASET = "8d3c1f7e-2b6a-4c11-9d0e-5f6a7b8c9d01";
const Q = { id: "4f1e0c52-1a2b-4c3d-8e9f-0a1b2c3d4e51", name: "question" };

const promptCard = (over = {}) => ({
  experimentType: "llm",
  targetType: "prompt",
  promptId: "1b2c3d4e-0000-4000-8000-000000000001",
  promptVersion: "1b2c3d4e-0000-4000-8000-000000000002",
  model: [{ value: "gpt-4o-mini", providers: "openai" }],
  modelParams: {},
  configuration: { toolChoice: "auto", tools: [] },
  variables: ["question"],
  variableMapping: { question: Q.id },
  ...over,
});

const form = (over = {}) => ({
  ...emptyExperimentValues(),
  name: "Trials and concurrency",
  promptConfig: [promptCard()],
  ...over,
});

const submit = (values) => {
  const body = experimentBodyOfValues(values, { datasetId: DATASET });
  return {
    body,
    wire: wireExperimentBody(body, { columns: [Q] }, false),
  };
};

afterEach(() => {
  setLaunchOverrideForTest(null);
});

describe("trials and concurrency travel to the create call", () => {
  it("sends trials=3 and max_concurrency=4 without blocking Run", () => {
    const { wire } = submit(form({ trials: 3, maxConcurrency: 4 }));
    expect(wire.blocks).toEqual([]);
    expect(wire.body.trials).toBe(3);
    expect(wire.body.max_concurrency).toBe(4);
    expect(unknownFields(wire.body, "ExperimentCreateV2")).toEqual([]);
  });

  it("omits default trials=1 and max_concurrency=10 on a plain create", () => {
    const { wire } = submit(form({ trials: 1, maxConcurrency: 10 }));
    expect(wire.blocks).toEqual([]);
    expect(wire.body).not.toHaveProperty("trials");
    expect(wire.body).not.toHaveProperty("max_concurrency");
  });

  it("reads back stored trials and max_concurrency from experiment detail and keeps them on duplicate", () => {
    const duplicated = valuesFromExperiment(
      {
        name: "Repeated run",
        experiment_type: "llm",
        trials: 3,
        max_concurrency: 4,
        runs: [],
      },
      { mode: "duplicate" },
    );
    expect(duplicated.trials).toBe(3);
    expect(duplicated.maxConcurrency).toBe(4);
    const { wire } = submit({
      ...duplicated,
      promptConfig: [promptCard()],
    });
    expect(wire.blocks).toEqual([]);
    expect(wire.body.trials).toBe(3);
    expect(wire.body.max_concurrency).toBe(4);
  });

  it("blocks nondefault trials and max_concurrency when exp.new.runSettings is off", () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: false,
      showUnreleased: false,
      madeReal: [],
    });
    const { wire } = submit(form({ trials: 3, maxConcurrency: 4 }));
    expect(wire.blocks.map((block) => block.field).sort()).toEqual([
      "max_concurrency",
      "trials",
    ]);
    expect(wire.body).not.toHaveProperty("trials");
    expect(wire.body).not.toHaveProperty("max_concurrency");
  });
});
