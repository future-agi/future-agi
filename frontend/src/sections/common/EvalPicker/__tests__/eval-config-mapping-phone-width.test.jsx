/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { screen } from "@testing-library/react";
import { rulesOf } from "src/utils/__tests__/styleRules";

import EvalPickerProvider from "../context/EvalPickerProvider";
import EvalPickerConfigFull from "../EvalPickerConfigFull";

// On a 390px phone the eval config drawer used to keep its desktop split:
// the prompt panel and the "Task — Variable Mapping" panel side by side,
// each about 170px wide, with the mapping table cut at the right. On a phone
// the two panels stack at full width and scroll together, and the resize
// handle is hidden. A status line in the action bar ("Map all variables to
// enable testing & adding") takes its own row above the buttons instead of a
// 50px column beside them. From sm up nothing changes.

const PHONE = "@media(max-width:599.95px)";

const { capturedProps } = vi.hoisted(() => ({
  capturedProps: { tracing: null, llmPrompt: null, instruction: null },
}));

vi.mock("src/sections/evals/components/TracingTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    capturedProps.tracing = props;
    return <div data-testid="tracing-test-mode" />;
  });
  M.displayName = "TracingTestModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});

vi.mock("src/sections/evals/components/SimulationTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "SimulationTestModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/CreateSimulationPreviewMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "CreateSimulationPreviewModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/TestPlayground", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TestPlaygroundMock";
  return { default: M };
});

vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: () => <div />,
  FAGI_MODEL_VALUES: new Set(),
}));

vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: (props) => {
    capturedProps.instruction = props;
    return <div />;
  },
}));

// LLMPromptEditor renders the ModelSelector inline, so its `model` prop is
// the hydrated model the user actually sees in the chip.
vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: (props) => {
    capturedProps.llmPrompt = props;
    return <div data-testid="llm-prompt-editor" />;
  },
}));

vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: () => <div />,
}));

// Renders the tooltip title as plain text whenever `show` is true, so tests
// can assert on the disabled-reason copy without simulating a real hover.
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ show, title, children }) => (
    <span data-tooltip-host>
      {children}
      {show && title ? <span data-testid="tooltip-text">{title}</span> : null}
    </span>
  ),
}));

// Transitive import of the real TaskLivePreview (needed for the real
// buildApiFilterArray); its module-scope localStorage read breaks under
// the test environment.
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div />,
}));

// Hook mocks must return referentially stable values — a fresh object per
// call re-triggers every downstream useMemo/useEffect and loops the render.
const {
  stableEvalDetail,
  stableUpdateEval,
  stableVersions,
  stableCreateVersion,
  stableCompositeDetail,
  stableUnionKeys,
} = vi.hoisted(() => ({
  stableEvalDetail: {
    data: {
      id: "tpl-1",
      name: "toxicity",
      owner: "system",
      eval_type: "agent",
      output_type: "pass_fail",
      instructions: "Template instructions",
      config: { model: "template-model", tools: { template: true } },
    },
    isLoading: false,
    isError: false,
  },
  stableUpdateEval: { mutate: () => {}, mutateAsync: async () => ({}) },
  stableVersions: { data: { versions: [] } },
  stableCreateVersion: { mutateAsync: async () => ({}) },
  stableCompositeDetail: { data: null },
  stableUnionKeys: [],
}));

vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useEvalDetail: () => stableEvalDetail,
  useUpdateEval: () => stableUpdateEval,
}));

vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: () => stableVersions,
  useCreateEvalVersion: () => stableCreateVersion,
}));

vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCompositeDetail: () => stableCompositeDetail,
}));

vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenInputs: () => ({ keys: stableUnionKeys }),
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
    useFeatureLocked: () => ({ locked: false, isLoading: false }),
    useFeatureDenied: () => false,
    useCapabilities: () => ({ data: undefined, isLoading: false }),
  };
});
const { deploymentMode } = vi.hoisted(() => ({
  // Mutable on purpose: TH-7177 tests flip the mode per test. Reset in the
  // gating suite's beforeEach; default matches cloud so other suites keep
  // seeing the pre-existing UI.
  deploymentMode: { mode: "cloud", isCloud: true, isOSS: false, isEE: false },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => deploymentMode,
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
    useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  };
});

const renderTaskConfig = () =>
  render(
    <EvalPickerProvider
      source="task"
      sourceId="project-1"
      sourceRowType="spans"
      sourceColumns={[]}
      existingEvals={[]}
      onEvalAdded={() => {}}
      onClose={() => {}}
      initialEval={null}
    >
      <EvalPickerConfigFull
        evalData={{ id: "tpl-1", templateId: "tpl-1", name: "toxicity" }}
        onBack={() => {}}
        onSave={() => {}}
        isSaving={false}
      />
    </EvalPickerProvider>,
  );

// Splits the document's emotion CSS into top-level rules ("base") and the
// rules inside each @media block.
const cssByMedia = () => {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const blocks = [];
  let i = 0;
  while (i < css.length) {
    const open = css.indexOf("{", i);
    if (open < 0) break;
    const head = css.slice(i, open).trim();
    if (head.startsWith("@media")) {
      let depth = 1;
      let j = open + 1;
      while (j < css.length && depth > 0) {
        if (css[j] === "{") depth += 1;
        if (css[j] === "}") depth -= 1;
        j += 1;
      }
      blocks.push({
        media: head.replace(/\s+/g, ""),
        body: css.slice(open + 1, j - 1),
      });
      i = j;
    } else {
      const close = css.indexOf("}", open);
      blocks.push({ media: "base", body: css.slice(i, close + 1) });
      i = close + 1;
    }
  }
  return blocks;
};

// Declarations of the rule `.<class><child selector>{...}`, by media query.
const nestedRules = (el, child) => {
  const selectors = [...el.classList]
    .filter((c) => c.startsWith("css-"))
    .map((cls) => `.${cls}${child}`);
  const out = {};
  cssByMedia().forEach(({ media, body }) => {
    const re = /([^{}]+)\{([^}]*)\}/g;
    let m = re.exec(body);
    while (m) {
      const matches = m[1]
        .split(",")
        .some((sel) => selectors.includes(sel.trim()));
      if (matches) {
        out[media] = out[media] ?? {};
        m[2].split(";").forEach((decl) => {
          const k = decl.indexOf(":");
          if (k > 0)
            out[media][decl.slice(0, k).trim()] = decl
              .slice(k + 1)
              .replace(/\s+/g, "");
        });
      }
      m = re.exec(body);
    }
  });
  return out;
};

describe("Eval config drawer with Task — Variable Mapping on a phone", () => {
  it("stacks the config and mapping panels at full width, desktop split unchanged", async () => {
    renderTaskConfig();
    expect(
      await screen.findByText("Task — Variable Mapping"),
    ).toBeInTheDocument();
    const container = document.querySelector(".panels-container");
    const frame = container.parentElement;

    expect(rulesOf(frame)[PHONE]?.["overflow-y"]).toBe("auto");
    expect(nestedRules(frame, ">.panels-container")[PHONE]).toMatchObject({
      "flex-direction": "column!important",
      height: "auto!important",
    });
    expect(
      nestedRules(frame, ">.panels-container>.first-panel")[PHONE],
    ).toMatchObject({ width: "100%!important", height: "auto!important" });
    expect(
      nestedRules(frame, ">.panels-container>.second-panel")[PHONE],
    ).toMatchObject({ width: "100%!important", height: "auto!important" });
    expect(
      nestedRules(frame, ">.panels-container>.divider-handle")[PHONE],
    ).toMatchObject({ display: "none" });

    // The status line of the action bar takes its own row above the buttons.
    const bar = screen.getByTestId("eval-config-action-bar");
    expect(rulesOf(bar)[PHONE]?.["flex-wrap"]).toBe("wrap");
    expect(nestedRules(bar, ">.MuiTypography-root")[PHONE]).toMatchObject({
      "flex-basis": "100%",
    });
    expect(rulesOf(bar).base["flex-wrap"]).toBeUndefined();

    // From sm up the side-by-side split keeps its desktop rules.
    expect(rulesOf(frame).base["overflow-y"]).toBeUndefined();
    for (const child of [
      ">.panels-container",
      ">.panels-container>.first-panel",
      ">.panels-container>.second-panel",
      ">.panels-container>.divider-handle",
    ]) {
      expect(Object.keys(nestedRules(frame, child))).toEqual(
        expect.not.arrayContaining(["base"]),
      );
    }
  });
});
