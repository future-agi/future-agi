import { describe, expect, it } from "vitest";
import { initialEvalFromRow, serializeEvalEdit } from "./savedSimulationEval";

const rowWith = (config) => ({
  id: "cfg-1",
  name: "tone",
  template_id: "tpl-1",
  mapping: { output: "transcript" },
  config,
});

const selectionWith = (overrides) => ({
  templateId: "tpl-1",
  name: "tone",
  mapping: { output: "transcript" },
  versionId: null,
  evalTemplate: { id: "tpl-1", pass_threshold: 0.6 },
  ...overrides,
  config: { pass_threshold: overrides.pass_threshold },
});

describe("initialEvalFromRow", () => {
  it.each([
    ["the requirement's threshold", { pass_threshold: 0.8 }, 0.8],
    [
      "the run setting over it, even at 0",
      { pass_threshold: 0.8, run_config: { pass_threshold: 0 } },
      0,
    ],
  ])("opens on %s", (_case, config, expected) => {
    expect(initialEvalFromRow(rowWith(config)).run_config.pass_threshold).toBe(
      expected,
    );
  });

  it("opens with no threshold when none was saved", () => {
    expect(initialEvalFromRow(rowWith({ required: true })).run_config).toEqual(
      {},
    );
  });
});

describe("serializeEvalEdit", () => {
  it("leaves out the template's default threshold when none was saved", () => {
    const { config } = serializeEvalEdit(
      selectionWith({ pass_threshold: 0.6 }),
      rowWith({}),
    );
    expect(config).toEqual({ run_config: {} });
  });

  it.each([
    ["a threshold the person moved", { pass_threshold: 0.9 }, {}, 0.9],
    [
      "a saved threshold that equals the default",
      { pass_threshold: 0.6 },
      { pass_threshold: 0.6 },
      0.6,
    ],
    [
      "the threshold of a version the person picked",
      { pass_threshold: 0.6, versionId: "ver-1" },
      {},
      0.6,
    ],
  ])("sends %s", (_case, selection, saved, expected) => {
    const { config } = serializeEvalEdit(
      selectionWith(selection),
      rowWith(saved),
    );
    expect(config.pass_threshold).toBe(expected);
    expect(config.run_config.pass_threshold).toBe(expected);
  });

  const pinned = {
    version_pin: "v1",
    run_config: { version_pin: "v1", pinned_version_id: "ver-1" },
  };

  it("clears the saved version when the default version is chosen", () => {
    const { config } = serializeEvalEdit(
      selectionWith({ pass_threshold: 0.6, pinned_version_id: null }),
      rowWith(pinned),
    );
    expect(config).toEqual({
      version_pin: null,
      run_config: { version_pin: null, pinned_version_id: null },
    });
  });

  it("leaves out the saved version's own threshold when the version was kept", () => {
    const { config } = serializeEvalEdit(
      selectionWith({
        pass_threshold: 0.7,
        versionId: "ver-1",
        versionPin: "v1",
        pinned_version_id: "ver-1",
        isDirty: false,
      }),
      rowWith(pinned),
    );
    expect(config).toEqual(pinned);
  });

  it("drops the old version's label when the new version has none yet", () => {
    const { config } = serializeEvalEdit(
      selectionWith({
        pass_threshold: 0.6,
        versionId: "ver-3",
        pinned_version_id: "ver-3",
      }),
      rowWith(pinned),
    );
    expect(config.version_pin).toBeNull();
    expect(config.run_config).toMatchObject({
      version_pin: null,
      pinned_version_id: "ver-3",
    });
  });
});
