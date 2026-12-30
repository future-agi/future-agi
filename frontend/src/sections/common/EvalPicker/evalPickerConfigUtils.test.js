import { taskCodeInputs } from "src/utils/codeEvalParams";
import { describe, expect, it } from "vitest";

import {
  buildCompositeSourceModeProps,
  buildDataInjection,
  contextOptionsForRowType,
  defaultExperimentEvalName,
  extractCodeEvaluateParams,
  mergeCodeFunctionParamsSchema,
  splitCodeEvaluateParams,
  getSourceModeVariables,
  hostContextDefaults,
  sendableContextOptions,
} from "./evalPickerConfigUtils";

describe("defaultExperimentEvalName", () => {
  it("gives the name the experiment wizard saves, with no timestamp", () => {
    expect(defaultExperimentEvalName("task_completion")).toBe(
      "Task completion",
    );
    expect(defaultExperimentEvalName("toxicity")).toBe("Toxicity");
    expect(defaultExperimentEvalName("pii-check-2")).toBe("pii-check-2");
  });

  it("adds a version only when that exact name is in use", () => {
    expect(defaultExperimentEvalName("toxicity", ["toxicity", "Tone"])).toBe(
      "Toxicity",
    );
    expect(defaultExperimentEvalName("toxicity", ["Toxicity"])).toBe(
      "Toxicity_v2",
    );
    expect(
      defaultExperimentEvalName("toxicity", ["Toxicity", "Toxicity_v2"]),
    ).toBe("Toxicity_v3");
  });

  it("keeps within the 50 characters the server accepts", () => {
    const first = defaultExperimentEvalName("a".repeat(60));
    expect(first).toHaveLength(50);
    const second = defaultExperimentEvalName("a".repeat(60), [first]);
    expect(second).toHaveLength(50);
    expect(second.endsWith("_v2")).toBe(true);
  });
});

describe("contextOptionsForRowType", () => {
  it("maps each known row type to its default data_injection flags", () => {
    expect(contextOptionsForRowType("spans")).toEqual(["span_context"]);
    expect(contextOptionsForRowType("traces")).toEqual(["trace_context"]);
    expect(contextOptionsForRowType("sessions")).toEqual(["session_context"]);
    expect(contextOptionsForRowType("voiceCalls")).toEqual(["call_context"]);
  });

  it("returns null for unknown / missing row types so the caller can fall back", () => {
    expect(contextOptionsForRowType(undefined)).toBeNull();
    expect(contextOptionsForRowType(null)).toBeNull();
    expect(contextOptionsForRowType("")).toBeNull();
    expect(contextOptionsForRowType("unknown")).toBeNull();
  });
});

describe("buildDataInjection", () => {
  it("defaults to variables_only for empty / undefined input", () => {
    expect(buildDataInjection()).toEqual({ variables_only: true });
    expect(buildDataInjection([])).toEqual({ variables_only: true });
    expect(buildDataInjection(["variables_only"])).toEqual({
      variables_only: true,
    });
  });

  it("maps each context option to its specific flag", () => {
    expect(buildDataInjection(["dataset_row"])).toEqual({ full_row: true });
    expect(buildDataInjection(["span_context"])).toEqual({
      span_context: true,
    });
    expect(buildDataInjection(["trace_context"])).toEqual({
      trace_context: true,
    });
    expect(buildDataInjection(["session_context"])).toEqual({
      session_context: true,
    });
    expect(buildDataInjection(["call_context"])).toEqual({
      call_context: true,
    });
  });

  it("accepts a legacy full_row option as an alias for dataset_row", () => {
    expect(buildDataInjection(["full_row"])).toEqual({ full_row: true });
  });

  it("combines multiple selections into a single flag dict", () => {
    expect(buildDataInjection(["span_context", "call_context"])).toEqual({
      span_context: true,
      call_context: true,
    });
  });
});

describe("task JavaScript entry point selection", () => {
  const main = "function main({ vote }) { return evaluate[vote]; }";

  it("uses main when evaluate is a constant lookup object", () => {
    expect(taskCodeInputs(`const evaluate = { yes: 1, no: 0 }; ${main}`, "javascript"))
      .toEqual([{ name: "vote", required: true }]);
  });

  it("prefers callable evaluate over main", () => {
    expect(taskCodeInputs(`${main} const evaluate = ({ choice }) => choice;`, "javascript"))
      .toEqual([{ name: "choice", required: true }]);
  });

  it("does not guess main for an evaluate initializer of unknown type", () => {
    expect(taskCodeInputs(`const evaluate = getEvaluator(); ${main}`, "javascript"))
      .toBeNull();
  });
});

describe("extractCodeEvaluateParams", () => {
  describe("guard clauses", () => {
    it("returns an empty array for empty / missing code", () => {
      expect(extractCodeEvaluateParams("", "python")).toEqual([]);
      expect(extractCodeEvaluateParams(null, "python")).toEqual([]);
      expect(extractCodeEvaluateParams(undefined, "python")).toEqual([]);
    });

    it("returns an empty array for unsupported languages", () => {
      const code = "def evaluate(input, output): return 0";
      expect(extractCodeEvaluateParams(code, "ruby")).toEqual([]);
      expect(extractCodeEvaluateParams(code, "go")).toEqual([]);
    });

    it("defaults to python parsing when language is falsy", () => {
      const code = "def evaluate(input, output): return 0";
      expect(extractCodeEvaluateParams(code, undefined)).toEqual([
        "input",
        "output",
      ]);
      expect(extractCodeEvaluateParams(code, "")).toEqual(["input", "output"]);
    });
  });

  describe("python", () => {
    it("parses the default template signature", () => {
      const code = `def evaluate(input: Any, output: Any, expected: Any, context: dict, **kwargs):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "output",
        "expected",
      ]);
    });

    it("includes user-added params alongside the standard ones", () => {
      const code = `def evaluate(input: Any, output: Any, expected: Any, random: Any, context: dict, **kwargs):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "output",
        "expected",
        "random",
      ]);
    });

    it("strips inline comments in multi-line signatures", () => {
      const code = `def evaluate(
    input: Any,       # Input to the AI system
    output: Any,
    expected: Any,    # Ground truth (may be None)
    context: dict,    # Mode-specific data
    **kwargs          # Additional mapped variables
):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "output",
        "expected",
      ]);
    });

    it("keeps params with nested generics intact (depth-aware split)", () => {
      const code = `def evaluate(input: Dict[str, int], output: List[Tuple[str, int]], expected: Any):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "output",
        "expected",
      ]);
    });

    it("ignores *args and **kwargs", () => {
      const code = `def evaluate(input, output, *args, **kwargs):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "output",
      ]);
    });

    it("ignores reserved params (context, self, cls)", () => {
      const code = `def evaluate(self, cls, input, context, custom):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "custom",
      ]);
    });

    it("drops type annotations and default values", () => {
      const code = `def evaluate(input: str = "x", output: int = 1, expected = None):
    return {"score": 1.0}`;
      expect(extractCodeEvaluateParams(code, "python")).toEqual([
        "input",
        "output",
        "expected",
      ]);
    });

    it("returns an empty array when there is no def evaluate", () => {
      expect(
        extractCodeEvaluateParams("def other(a, b): pass", "python"),
      ).toEqual([]);
      expect(extractCodeEvaluateParams("print('hi')", "python")).toEqual([]);
    });

    it("handles a parameter-less signature", () => {
      expect(
        extractCodeEvaluateParams("def evaluate():\n    return None", "python"),
      ).toEqual([]);
    });
  });

  describe("javascript", () => {
    it("parses the default destructured template", () => {
      const code = `function evaluate({ input, output, expected, context, ...kwargs }) {
  return { score: 1.0 };
}`;
      expect(extractCodeEvaluateParams(code, "javascript")).toEqual([
        "input",
        "output",
        "expected",
      ]);
    });

    it("includes user-added params alongside the standard ones", () => {
      const code = `function evaluate({ input, output, expected, random, context, ...kwargs }) {
  return { score: 1.0 };
}`;
      expect(extractCodeEvaluateParams(code, "javascript")).toEqual([
        "input",
        "output",
        "expected",
        "random",
      ]);
    });

    it("strips // and /* */ comments inside the destructuring", () => {
      const code = `function evaluate({
  input,    // the input
  output,   /* the output */
  expected,
  random,
  context,
  ...kwargs
}) {
  return { score: 1.0 };
}`;
      expect(extractCodeEvaluateParams(code, "javascript")).toEqual([
        "input",
        "output",
        "expected",
        "random",
      ]);
    });

    it("drops destructuring renames and default values", () => {
      const code = `function evaluate({ input, output: out, expected = null, random }) {}`;
      expect(extractCodeEvaluateParams(code, "javascript")).toEqual([
        "input",
        "output",
        "expected",
        "random",
      ]);
    });

    it("ignores ...rest params", () => {
      const code = `function evaluate({ input, output, ...rest }) {}`;
      expect(extractCodeEvaluateParams(code, "javascript")).toEqual([
        "input",
        "output",
      ]);
    });

    it("returns an empty array when not destructured", () => {
      // Parser intentionally only supports the destructured-object form
      // the JS template uses.
      const code = `function evaluate(input, output, expected) { return 0; }`;
      expect(extractCodeEvaluateParams(code, "javascript")).toEqual([]);
    });

    it("returns an empty array when there is no function evaluate", () => {
      expect(
        extractCodeEvaluateParams("function other(a) {}", "javascript"),
      ).toEqual([]);
    });
  });
});

describe("buildCompositeSourceModeProps", () => {
  it("does not expose adhoc config for non-composite evals", () => {
    expect(
      buildCompositeSourceModeProps({
        isComposite: false,
      }),
    ).toEqual({ isComposite: false });
  });

  it("builds and forwards composite adhoc config from current composite detail and weights", () => {
    expect(
      buildCompositeSourceModeProps({
        isComposite: true,
        fullEval: {
          aggregation_enabled: true,
          aggregation_function: "weighted_avg",
          composite_child_axis: "pass_fail",
          pass_threshold: 0.5,
        },
        compositeDetail: {
          aggregation_enabled: false,
          aggregation_function: "min",
          composite_child_axis: "percentage",
          pass_threshold: 0.7,
          children: [
            { child_id: "child-a", weight: 1.5 },
            { child_id: "child-b", weight: 2 },
          ],
        },
        compositeChildWeights: {
          "child-a": 3,
        },
      }),
    ).toEqual({
      isComposite: true,
      compositeAdhocConfig: {
        child_template_ids: ["child-a", "child-b"],
        child_configs: {},
        aggregation_enabled: false,
        aggregation_function: "min",
        composite_child_axis: "percentage",
        child_weights: {
          "child-a": 3,
          "child-b": 2,
        },
        pass_threshold: 0.7,
      },
    });
  });
});

describe("getSourceModeVariables", () => {
  it("returns base variables for non-composite evals", () => {
    expect(
      getSourceModeVariables({
        isComposite: false,
        variables: ["input"],
        compositeUnionKeys: ["child_input"],
      }),
    ).toEqual(["input"]);
  });

  it("returns composite union keys for composite evals", () => {
    expect(
      getSourceModeVariables({
        isComposite: true,
        variables: ["input"],
        compositeUnionKeys: ["child_input", "child_output"],
      }),
    ).toEqual(["child_input", "child_output"]);
  });
});

describe("host context defaults", () => {
  const HOSTED = ["call_context"];

  it("ticks the host's default only for an agent eval on an ordinary model", () => {
    expect(hostContextDefaults(HOSTED, "agent", "turing_large")).toEqual(
      HOSTED,
    );
    expect(hostContextDefaults(HOSTED, "code", "turing_large")).toEqual([]);
    expect(hostContextDefaults(HOSTED, "llm", "turing_large")).toEqual([]);
    expect(hostContextDefaults(HOSTED, "agent", "jev-latest")).toEqual([]);
    expect(
      hostContextDefaults(HOSTED, "agent", "decision/openrouter/liquid/d1"),
    ).toEqual([]);
    expect(hostContextDefaults(null, "agent", "turing_large")).toEqual([]);
  });

  it("never sends a host default to an eval that cannot read it", () => {
    expect(
      sendableContextOptions(HOSTED, HOSTED, "agent", "turing_large"),
    ).toEqual(HOSTED);
    expect(
      sendableContextOptions(HOSTED, HOSTED, "agent", "jev-latest"),
    ).toEqual(["variables_only"]);
    expect(
      sendableContextOptions(
        ["call_context", "dataset_row"],
        HOSTED,
        "code",
        "turing_large",
      ),
    ).toEqual(["dataset_row"]);
  });

  it("sends the options as they are where no host default applies", () => {
    const options = ["call_context"];
    expect(sendableContextOptions(options, null, "code", "turing_large")).toBe(
      options,
    );
  });
});

describe("splitCodeEvaluateParams", () => {
  it("makes only literal-default params static (Python)", () => {
    const code =
      'def evaluate(output: str, max_words_length: int = 100, ratio: float = 0.5, strict: bool = True, label: str = "ok", context=None, **kwargs):\n    return True';
    expect(splitCodeEvaluateParams(code, "python")).toEqual({
      parsed: true,
      mappingVars: ["output"],
      configParams: ["max_words_length", "ratio", "strict", "label"],
      functionParamsSchema: {
        max_words_length: { type: "integer", default: 100 },
        ratio: { type: "number", default: 0.5 },
        strict: { type: "boolean", default: true },
        label: { type: "string", default: "ok" },
      },
      acceptsExtra: true,
    });
  });

  it("keeps custom-named row inputs mappable", () => {
    const code = "def evaluate(question, answer):\n    return True";
    expect(splitCodeEvaluateParams(code, "python")).toEqual({
      parsed: true,
      mappingVars: ["question", "answer"],
      configParams: [],
      functionParamsSchema: {},
      acceptsExtra: false,
    });
  });

  it("keeps None, list and standard-var defaults mappable", () => {
    const code =
      "def evaluate(input, expected=None, reference=None, tags=['a'], n=-2, flag=true):\n    return True";
    const split = splitCodeEvaluateParams(code, "python");
    // `true` is not a Python literal, so `flag` is a row input like the backend.
    expect(split.mappingVars).toEqual([
      "input",
      "expected",
      "reference",
      "tags",
      "flag",
    ]);
    expect(split.functionParamsSchema).toEqual({
      n: { type: "integer", default: -2 },
    });
  });

  it("splits JavaScript destructured evaluate params", () => {
    const code =
      "function evaluate({ output, max_words_length = 100, strict = false, note = null, tag, ...kwargs }) { return { score: 1 }; }";
    expect(splitCodeEvaluateParams(code, "javascript")).toEqual({
      parsed: true,
      mappingVars: ["output", "note", "tag"],
      configParams: ["max_words_length", "strict"],
      functionParamsSchema: {
        max_words_length: { type: "integer", default: 100 },
        strict: { type: "boolean", default: false },
      },
      acceptsExtra: true,
    });
  });

  it("reads the value of an escaped default, not its source text", () => {
    const params = String.raw`sep="\n", tab='\t', pattern="\\d+", quote="\"", dash="\u2013\x2d"`;
    const values = {
      sep: "\n",
      tab: "\t",
      pattern: "\\d+",
      quote: '"',
      dash: "\u2013-",
    };
    for (const [code, language] of [
      [`def evaluate(output, ${params}):\n    return 1`, "python"],
      [`function evaluate({ output, ${params} }) { return 1; }`, "javascript"],
    ]) {
      const { functionParamsSchema } = splitCodeEvaluateParams(code, language);
      expect(
        Object.fromEntries(
          Object.entries(functionParamsSchema).map(([k, v]) => [k, v.default]),
        ),
      ).toEqual(values);
    }
  });

  it("reports unparsed code", () => {
    expect(splitCodeEvaluateParams("x = 1", "python").parsed).toBe(false);
    expect(splitCodeEvaluateParams("", "python").parsed).toBe(false);
  });
});

describe("mergeCodeFunctionParamsSchema", () => {
  const stored = {
    threshold: { type: "integer", default: 1, description: "Cutoff" },
    question: { default: null, required: true },
    removed: { type: "integer", default: 5 },
  };

  it("matches the backend merge rules", () => {
    const split = splitCodeEvaluateParams(
      "def evaluate(question, threshold=3):\n    return 1",
      "python",
    );
    expect(mergeCodeFunctionParamsSchema(split, stored)).toEqual({
      question: { default: null, required: true },
      threshold: { type: "integer", default: 3, description: "Cutoff" },
    });
    const withKwargs = splitCodeEvaluateParams(
      "def evaluate(question, threshold=3, **kwargs):\n    return 1",
      "python",
    );
    expect(mergeCodeFunctionParamsSchema(withKwargs, stored)).toEqual({
      question: { default: null, required: true },
      removed: { type: "integer", default: 5 },
      threshold: { type: "integer", default: 3, description: "Cutoff" },
    });
  });

  it("returns the stored schema when the code can't be parsed", () => {
    const split = splitCodeEvaluateParams("not code", "python");
    expect(mergeCodeFunctionParamsSchema(split, stored)).toBe(stored);
  });
});
