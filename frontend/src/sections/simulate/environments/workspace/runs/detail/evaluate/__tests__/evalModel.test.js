import { describe, expect, it } from "vitest";

import {
  EVAL_READS,
  defaultReadOf,
  evaluationAskBody,
  evaluationOfAsk,
  evaluationGroupsOf,
  failureTextOf,
  inputsOf,
  isMapped,
  kindsOfMapping,
  mappingLabelOf,
  mappingOf,
  mappingSummaryOf,
} from "../evalModel";
import { READS } from "../askModel";

// Entries of the ask's own listing ("what this run's ask can use"): each
// input carries the kind the server proposes, or null when it proposes none.
const TASK = {
  name: "Task success v2",
  description: "Did the agent complete the task?",
  eval_config_id: "cfg-1",
  inputs: [
    { key: "output", label: "Output", kind: "transcript" },
    { key: "expected", label: "Expected", kind: "scenario" },
  ],
};
const TOOLS = {
  name: "Tool use",
  description: "",
  eval_config_id: null,
  inputs: [{ key: "calls", label: "Calls", kind: "tool_calls" }],
};
const UNPROPOSED = {
  name: "Free form",
  description: "",
  eval_config_id: null,
  inputs: [{ key: "text", label: "Text", kind: null }],
};

describe("evaluationGroupsOf", () => {
  it("splits the listing into the environment's applied evaluations and the others, in its order", () => {
    const { applied, platform } = evaluationGroupsOf([TASK, TOOLS, UNPROPOSED]);
    expect(applied.map((one) => one.name)).toEqual(["Task success v2"]);
    expect(platform.map((one) => one.name)).toEqual(["Tool use", "Free form"]);
    expect(applied[0].key).toBe("applied:cfg-1");
    expect(platform[0].key).toBe("platform:Tool use");
  });

  it("tolerates a listing that has not loaded", () => {
    expect(evaluationGroupsOf(undefined)).toEqual({
      applied: [],
      platform: [],
    });
  });
});

describe("mapping", () => {
  it("starts each input on the kind the server proposes", () => {
    expect(mappingOf(TASK)).toEqual({
      output: "transcript",
      expected: "scenario",
    });
    expect(mappingOf(TOOLS)).toEqual({ calls: "tool_calls" });
    expect(isMapped(mappingOf(TASK))).toBe(true);
  });

  it("leaves an input the server proposes nothing for empty, so it is not mapped", () => {
    expect(defaultReadOf(UNPROPOSED.inputs[0])).toBe("");
    expect(mappingOf(UNPROPOSED)).toEqual({ text: "" });
    expect(isMapped(mappingOf(UNPROPOSED))).toBe(false);
    expect(isMapped(mappingOf(UNPROPOSED, { text: "transcript" }))).toBe(true);
  });

  it("takes the person's pick over the proposal", () => {
    expect(mappingOf(TASK, { output: "tool_calls" }).output).toBe("tool_calls");
  });

  it("starts an input on no kind when the proposal is not one it can read", () => {
    expect(defaultReadOf({ key: "a", kind: "audio" })).toBe("");
    expect(inputsOf(undefined)).toEqual([]);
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
      { name: "Audio quality", eval_config_id: null },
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

// A field error comes back as a 400 whose text is "questions: <index>: <field>:
// <sentence>", the same at the check and the launch.
const fieldError = (x, code = "invalid") => ({
  status: false,
  type: "validation_error",
  code,
  message: `questions: ${x}`,
  detail: `questions: ${x}`,
  attr: "questions",
  details: { questions: [x] },
});

describe("failureTextOf", () => {
  it("reads a field error as the server's sentence, without the field path", () => {
    expect(
      failureTextOf(
        fieldError("0: mapping: Say what each input of the eval reads."),
      ),
    ).toBe("Say what each input of the eval reads.");
    expect(failureTextOf(fieldError("0: mapping: At most 50 inputs."))).toBe(
      "At most 50 inputs.",
    );
    expect(
      failureTextOf(
        fieldError(
          '0: kinds: 0: "transcrip" is not a valid choice.',
          "invalid_choice",
        ),
      ),
    ).toBe('"transcrip" is not a valid choice.');
  });

  it("says a sentence repeated for several fields once", () => {
    expect(
      failureTextOf(
        fieldError(
          "0: question: A configured eval has no typed question fields.; answer_type: A configured eval has no typed question fields.; labels: A configured eval has no typed question fields.",
        ),
      ),
    ).toBe("A configured eval has no typed question fields.");
  });

  it("keeps a coded refusal's message, and falls back when there is none", () => {
    expect(
      failureTextOf({
        code: "mapping_kind_invalid",
        question: "q1",
        input: "output",
        message: "Output can't read the recording.",
      }),
    ).toBe("Output can't read the recording.");
    expect(failureTextOf({ message: "Network Error" })).toBe("Network Error");
    expect(failureTextOf({}, "Couldn't check these trials")).toBe(
      "Couldn't check these trials",
    );
    expect(failureTextOf(undefined, "Couldn't check")).toBe("Couldn't check");
  });
});
