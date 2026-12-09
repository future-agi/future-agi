import { describe, expect, it } from "vitest";
import {
  emptyExperimentValues,
  experimentExtras,
  valuesFromExperiment,
} from "../experimentFormValues";
import { hydrateHttpSourceValues, serverExperimentBody } from "../serverBody";

const historicalRun = {
  run_id: "saved-run",
  target_type: "prompt",
  target: {
    prompt_id: "saved-prompt",
    prompt_version_id: "saved-version",
    model: "test-model",
  },
  concurrency: 8,
  trial_reducer: { kind: "median" },
  error_policy: "exclude",
};

const detail = (overrides = {}) => ({
  name: "Saved settings",
  experiment_type: "llm",
  trials: 3,
  max_concurrency: 2,
  trial_reducer: { kind: "at_least", n: 2 },
  error_policy: "zero",
  runs: [historicalRun],
  ...overrides,
});

const readPaths = [
  ["run catalog", (saved) => valuesFromExperiment(saved)],
  [
    "classic prompt",
    (saved) => hydrateHttpSourceValues(emptyExperimentValues(), saved),
  ],
  [
    "classic HTTP",
    (saved) =>
      hydrateHttpSourceValues(emptyExperimentValues(), {
        ...saved,
        http_configs: [
          {
            id: "http-source",
            order: 0,
            name: "Saved endpoint",
            http: { url: "https://endpoint.example/answer", method: "POST" },
            variable_mapping: {},
          },
        ],
      }),
  ],
];

describe.each(readPaths)("run settings readback through %s", (_name, read) => {
  it("keeps the saved experiment settings rather than a historical run", () => {
    const saved = detail();
    const before = structuredClone(saved);
    const values = read(saved);
    expect(values).toMatchObject({
      trials: 3,
      maxConcurrency: 2,
      trialReducer: { kind: "at_least", n: 2 },
      errorPolicy: "zero",
    });
    expect(experimentExtras(values)).toMatchObject({
      trials: 3,
      max_concurrency: 2,
      trial_reducer: { kind: "at_least", n: 2 },
      error_policy: "zero",
    });
    expect(saved).toEqual(before);
  });

  it("does not resurrect a historical reducer or policy after an explicit reset", () => {
    const values = read(detail({ trial_reducer: null, error_policy: null }));
    expect(values.trialReducer).toBeNull();
    expect(values.errorPolicy).toBeNull();
    const body = experimentExtras(values);
    expect(body).not.toHaveProperty("trial_reducer");
    expect(body).not.toHaveProperty("error_policy");
  });

  it("retains historical settings when the experiment does not supply them", () => {
    const values = read({ name: "Legacy settings", runs: [historicalRun] });
    expect(values).toMatchObject({
      trials: 1,
      maxConcurrency: 8,
      trialReducer: { kind: "median" },
      errorPolicy: "exclude",
    });
  });

  it("uses classic defaults only when no saved settings exist", () => {
    const values = read({ name: "No settings", runs: [] });
    expect(values).toMatchObject({
      trials: 1,
      maxConcurrency: 10,
      trialReducer: null,
      errorPolicy: null,
    });
  });
});

it("preserves nondefault settings on duplicate without bypassing field admission", () => {
  const values = valuesFromExperiment(detail(), { mode: "duplicate" });
  const body = experimentExtras(values);
  expect(values.name).toBe("Saved settings (copy)");
  expect(body).toMatchObject({
    trials: 3,
    max_concurrency: 2,
    trial_reducer: { kind: "at_least", n: 2 },
  });
  // Trials and max_concurrency travel on create; trial_reducer still blocks.
  const wire = serverExperimentBody(body);
  expect(wire.body.trials).toBe(3);
  expect(wire.body.max_concurrency).toBe(2);
  expect(wire.blocks.map((block) => block.field)).toContain("trial_reducer");
  expect(wire.body).not.toHaveProperty("trial_reducer");
});

const acceptedLimits = [
  { label: "token", limits: { tokens: 64 } },
  { label: "message", limits: { messages: 8 } },
  { label: "price", limits: { cost_usd: 0.01 } },
];

describe.each([
  ["create", false],
  ["edit", true],
])("release settings admission on %s", (_mode, isEditing) => {
  it("blocks median and omits its unsupported field", () => {
    const wire = serverExperimentBody(
      { trial_reducer: { kind: "median" } },
      { isEditing },
    );
    expect(wire.body).not.toHaveProperty("trial_reducer");
    expect(wire.blocks.map((block) => block.field)).toEqual(["trial_reducer"]);
  });

  it.each([
    { label: "repeated rows", settings: { trials: 3 } },
    { label: "parallel rows", settings: { max_concurrency: 2 } },
  ])("handles $label according to the contract", ({ settings }) => {
    const field = Object.keys(settings)[0];
    const wire = serverExperimentBody(settings, { isEditing });
    if (isEditing) {
      expect(wire.body).not.toHaveProperty(field);
      expect(wire.blocks.map((block) => block.field)).toEqual([field]);
    } else {
      expect(wire.blocks).toEqual([]);
      expect(wire.body[field]).toBe(settings[field]);
    }
  });

  it("omits default-equivalent unsupported fields without blocking", () => {
    const wire = serverExperimentBody(
      { trials: 1, trial_reducer: null, max_concurrency: 10 },
      { isEditing },
    );
    expect(wire.body).toEqual({});
    expect(wire.blocks).toEqual([]);
  });

  it.each(acceptedLimits)(
    "sends $label limits with the time limit unchanged",
    ({ limits }) => {
      const body = { limits: { ...limits, timeout_s: 30 } };
      const before = structuredClone(body);
      const wire = serverExperimentBody(body, { isEditing });
      expect(wire.blocks).toEqual([]);
      expect(wire.body.limits).toEqual({ ...limits, timeout_s: 30 });
      expect(body).toEqual(before);
    },
  );

  it("sends an accepted time limit unchanged", () => {
    const wire = serverExperimentBody(
      { limits: { timeout_s: 30 } },
      { isEditing },
    );
    expect(wire.body.limits).toEqual({ timeout_s: 30 });
    expect(wire.blocks).toEqual([]);
  });
});

it.each(acceptedLimits)(
  "sends $label limits lifted from a prompt card",
  ({ limits }) => {
    const wire = serverExperimentBody({
      prompt_config: [{ row_limits: { ...limits, timeout_s: 30 } }],
    });
    expect(wire.blocks).toEqual([]);
    expect(wire.body.limits).toEqual({ ...limits, timeout_s: 30 });
    expect(wire.body.prompt_config[0]).not.toHaveProperty("row_limits");
  },
);
