import { describe, expect, it } from "vitest";

import {
  EVAL_READS,
  defaultReadOf,
  evaluationAskBody,
  evaluationOfAsk,
  inputsOf,
  isMapped,
  kindsOfMapping,
  mappingLabelOf,
  mappingOf,
  mappingSummaryOf,
  offeredEvaluationsOf,
} from "../evalModel";
import { READS } from "../askModel";

const TASK = {
  id: "cfg-1",
  name: "Task success v2",
  runnable: true,
  inputs: [
    { key: "output", source: "transcript", label: "Output" },
    {
      key: "expected",
      source: "scenario_columns.situation.value",
      label: "Expected",
    },
  ],
};
const RECORDING = {
  name: "Audio quality",
  inputs: [{ key: "audio", source: "voice_recording", label: "Audio" }],
};

describe("offeredEvaluationsOf", () => {
  it("lists the applied evaluations first and the platform's others after", () => {
    const { applied, platform } = offeredEvaluationsOf(
      [TASK, { ...TASK, id: "cfg-2", name: "Off", runnable: false }],
      [{ ...TASK, id: undefined }, RECORDING],
    );
    expect(applied.map((one) => one.name)).toEqual(["Task success v2"]);
    // The platform copy of an applied evaluation is not offered twice.
    expect(platform.map((one) => one.name)).toEqual(["Audio quality"]);
    expect(applied[0].key).toBe("applied:cfg-1");
    expect(platform[0].key).toBe("platform:Audio quality");
  });

  it("tolerates lists that have not loaded", () => {
    expect(offeredEvaluationsOf(undefined, undefined)).toEqual({
      applied: [],
      platform: [],
    });
  });
});

describe("mapping", () => {
  it("starts each input on the part its source names", () => {
    expect(mappingOf(TASK)).toEqual({
      output: "transcript",
      expected: "scenario",
    });
    expect(isMapped(mappingOf(TASK))).toBe(true);
  });

  it("leaves an input nothing fills by default empty, so it is not mapped", () => {
    expect(defaultReadOf(RECORDING.inputs[0])).toBe("");
    expect(mappingOf(RECORDING)).toEqual({ audio: "" });
    expect(isMapped(mappingOf(RECORDING))).toBe(false);
    expect(isMapped(mappingOf(RECORDING, { audio: "transcript" }))).toBe(true);
  });

  it("takes the person's pick over the default", () => {
    expect(mappingOf(TASK, { output: "tool_calls" }).output).toBe("tool_calls");
  });

  it("reads inputs from required_keys when an evaluation lists none", () => {
    expect(inputsOf({ required_keys: ["tool_calls"] })).toEqual([
      { key: "tool_calls", source: "tool_calls", label: "tool calls" },
    ]);
    expect(isMapped({})).toBe(false);
  });

  it("names the evidence kinds a mapping reads, each once", () => {
    expect(
      kindsOfMapping({
        a: "tool_calls",
        b: "transcript",
        c: "tool_calls",
        d: "",
      }),
    ).toEqual(["tool_calls", "transcript"]);
  });

  it("says what a saved mapping read", () => {
    expect(
      mappingSummaryOf({ output: "transcript", expected: "scenario" }),
    ).toBe("output: Conversation · expected: Caller's goal");
  });
});

describe("EVAL_READS", () => {
  // An evaluation's input reads exactly one part of a trial: its value is one
  // evidence kind, never a mix such as the conversation with its tool calls.
  // Every kind but the recording can be mapped, as for a typed question.
  it("offers one evidence kind per entry, every kind but the recording, and no combined read", () => {
    const KINDS = [
      "transcript",
      "tool_calls",
      "agent_instructions",
      "scenario",
      "world_changes",
      "world_state_start",
      "world_state_end",
      "check_results",
      "agent_traces",
    ];
    expect(EVAL_READS.map((one) => one.value).sort()).toEqual(
      [...KINDS].sort(),
    );
    for (const one of EVAL_READS) {
      expect(one.kinds).toBeUndefined();
      expect(KINDS).toContain(one.value);
    }
    expect(EVAL_READS.some((one) => one.value === "conversation_tools")).toBe(
      false,
    );
    expect(EVAL_READS.some((one) => one.value === "audio")).toBe(false);
  });

  it("names every input of a saved mapping, the three the server proposes none for included", () => {
    const evaluation = {
      inputs: [
        { key: "start", label: "Start" },
        { key: "checks", label: "Checks" },
        { key: "traces", label: "Traces" },
      ],
    };
    expect(
      mappingLabelOf(evaluation, {
        start: "world_state_start",
        checks: "check_results",
        traces: "agent_traces",
      }),
    ).toBe(
      "Start: World at the start · Checks: Check results · Traces: Agent traces",
    );
  });

  it("names a kind it has no label for by the kind, not by leaving the input out", () => {
    expect(
      mappingLabelOf({ inputs: [{ key: "x", label: "X" }] }, { x: "new_kind" }),
    ).toBe("X: new kind");
  });

  it("leaves the combined read to typed questions", () => {
    expect(
      READS.find((one) => one.value === "conversation_tools")?.kinds,
    ).toEqual(["transcript", "tool_calls"]);
  });
});

describe("evaluationAskBody", () => {
  const mapping = { output: "transcript", expected: "scenario" };

  it("names the evaluation and its mapping, with no separate kinds, for the whole run", () => {
    expect(evaluationAskBody({ kind: "runs" }, TASK, mapping)).toEqual({
      selection: { kind: "runs" },
      questions: [
        {
          configured_eval: { name: "Task success v2", eval_config_id: "cfg-1" },
          mapping,
        },
      ],
    });
  });

  it("sends only the name for a platform evaluation, and the ticked trials", () => {
    const body = evaluationAskBody(
      { kind: "calls", callIds: ["c1"], note: "Failed trials" },
      { name: "Audio quality" },
      { audio: "transcript" },
    );
    expect(body.selection).toEqual({
      kind: "calls",
      call_ids: ["c1"],
      note: "Failed trials",
    });
    expect(body.questions[0].configured_eval).toEqual({
      name: "Audio quality",
    });
  });
});

describe("evaluationOfAsk", () => {
  it("is the evaluation a result used, and null for a typed question", () => {
    expect(
      evaluationOfAsk({ questions: [{ configured_eval: { name: "X" } }] }),
    ).toEqual({ name: "X" });
    expect(evaluationOfAsk({ questions: [{ name: "Did it?" }] })).toBeNull();
    expect(evaluationOfAsk(null)).toBeNull();
  });
});
