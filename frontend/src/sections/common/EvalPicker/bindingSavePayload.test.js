import { describe, expect, it } from "vitest";
import {
  buildBindingSavePayload,
  reconcileBindingSave,
} from "./bindingSavePayload";

const selection = {
  name: "quality-eval",
  templateId: "template-1",
  mapping: { output: "col-1" },
  config: { model: "turing_large" },
};

describe("buildBindingSavePayload instance description", () => {
  it("persists a dataset note, including an empty one that clears it", () => {
    expect(
      buildBindingSavePayload({ ...selection, description: "Saved note" }).config
        .description,
    ).toBe("Saved note");
    expect(
      buildBindingSavePayload({ ...selection, description: "" }).config
        .description,
    ).toBe("");
  });

  it("omits description when the selection does not carry one", () => {
    const payload = buildBindingSavePayload(selection);
    expect(payload.config).not.toHaveProperty("description");
    expect(payload).not.toHaveProperty("description");
  });
});

describe("buildBindingSavePayload judge model params", () => {
  it("forwards applied model_params into run_config, preserving zero", () => {
    const payload = buildBindingSavePayload({
      ...selection,
      model: "gpt-4o-mini",
      model_params: { temperature: 0, max_tokens: 256 },
    });
    expect(payload.config.run_config.model_params).toEqual({
      temperature: 0,
      max_tokens: 256,
    });
  });

  it("omits model_params when absent or empty", () => {
    expect(
      buildBindingSavePayload({ ...selection, model: "gpt-4o-mini" }).config
        .run_config?.model_params,
    ).toBeUndefined();
    expect(
      buildBindingSavePayload({
        ...selection,
        model: "gpt-4o-mini",
        model_params: {},
      }).config.run_config?.model_params,
    ).toBeUndefined();
  });

  it("keeps composite bindings free of model_params", () => {
    const payload = buildBindingSavePayload({
      ...selection,
      templateType: "composite",
      model_params: { temperature: 0 },
    });
    expect(payload.config.run_config?.model_params).toBeUndefined();
  });

  it("sends an edited temperature over the saved model_params", () => {
    const base = { ...selection, model: "gpt-4o-mini" };
    const initial = buildBindingSavePayload({
      ...base,
      model_params: { temperature: 0, max_tokens: 256 },
    });
    const draft = buildBindingSavePayload({
      ...base,
      model_params: { temperature: 0.5, max_tokens: 256 },
    });
    const { payload, changed } = reconcileBindingSave(
      initial,
      initial,
      draft,
      true,
      {},
    );
    expect(changed).toBe(true);
    expect(payload.config.run_config.model_params).toEqual({
      temperature: 0.5,
      max_tokens: 256,
    });
  });

  it("sends an edit that clears saved model_params as an empty override", () => {
    const base = { ...selection, model: "gpt-4o-mini" };
    const initial = buildBindingSavePayload({
      ...base,
      model_params: { temperature: 0 },
    });
    const draft = buildBindingSavePayload(base);
    const { payload, changed } = reconcileBindingSave(
      initial,
      initial,
      draft,
      true,
      {},
    );
    expect(changed).toBe(true);
    expect(payload.config.run_config.model_params).toEqual({});
  });
});
