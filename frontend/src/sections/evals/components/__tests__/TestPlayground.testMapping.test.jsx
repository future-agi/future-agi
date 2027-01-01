/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent } from "src/utils/test-utils";
import TestPlayground from "../TestPlayground";
import { resolveTestMappingSeed } from "../../utils/evalTestMapping";

// The Tracing and Dataset tabs are stubbed: these tests pin what the panel
// hands them (their seed) and what it reads back for Save Version.
const tabs = vi.hoisted(() => ({ tracing: [], dataset: [] }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: { versions: [] } }),
  useSetDefaultVersion: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({}),
  useExecuteCompositeEvalAdhoc: () => ({}),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({ handleError: vi.fn() }),
}));
vi.mock("../CodeEditor", () => ({ default: () => null }));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../SimulationTestMode", async () => ({
  default: (await import("react")).forwardRef(function SimulationPreview() {
    return null;
  }),
}));
vi.mock("../TracingTestMode", async () => {
  const { forwardRef, useEffect } = await import("react");
  return {
    default: forwardRef(function TracingStub(props) {
      useEffect(() => {
        tabs.tracing.push(props);
      }, []); // eslint-disable-line react-hooks/exhaustive-deps
      return null;
    }),
  };
});
vi.mock("../DatasetTestMode", async () => {
  const { forwardRef, useEffect } = await import("react");
  return {
    default: forwardRef(function DatasetStub(props) {
      useEffect(() => {
        tabs.dataset.push(props);
      }, []); // eslint-disable-line react-hooks/exhaustive-deps
      return null;
    }),
  };
});

const PROJECT = "00000000-0000-4000-8000-000000000001";
const SAVED = {
  tracing: {
    mapping: { response: "span.output", removed: "span.input" },
    project_id: PROJECT,
    row_type: "Trace",
  },
  dataset: { mapping: { response: "answer" } },
};

const seedFor = (key, testMapping) => ({
  key,
  ...resolveTestMappingSeed({ test_mapping: testMapping }),
});

const renderPlayground = (props = {}) => {
  const ref = React.createRef();
  const view = (extra) => (
    <TestPlayground
      ref={ref}
      templateId="template-1"
      evalType="llm"
      instructions="Is {{response}} correct?"
      {...props}
      {...extra}
    />
  );
  const utils = render(view());
  return { ref, rerender: (extra) => utils.rerender(view(extra)) };
};

beforeEach(() => {
  tabs.tracing.length = 0;
  tabs.dataset.length = 0;
  window.history.replaceState({}, "", "/");
});

describe("Test panel seeds from the viewed version", () => {
  it("hands each tab only its own saved mapping, limited to today's variables", async () => {
    renderPlayground({ testMappingSeed: seedFor(1, SAVED) });

    await userEvent.click(screen.getByRole("tab", { name: "Tracing" }));
    const tracing = tabs.tracing.at(-1);
    expect(tracing.initialMapping).toEqual({ response: "span.output" });
    expect(tracing.seedProjectId).toBe(PROJECT);
    expect(tracing.seedRowType).toBe("Trace");
    // Seeds stay changeable: the lock props are not used.
    expect(tracing.initialProjectId).toBeUndefined();
    expect(tracing.initialRowType).toBeUndefined();

    await userEvent.click(screen.getByRole("tab", { name: "Dataset" }));
    const dataset = tabs.dataset.at(-1);
    expect(dataset.preferredMapping).toEqual({ response: "answer" });
    expect(dataset.initialMapping).toBeUndefined();
  });

  it("remounts the open tab with the new seed when another version loads", async () => {
    const { rerender } = renderPlayground({
      testMappingSeed: seedFor(1, SAVED),
    });
    await userEvent.click(screen.getByRole("tab", { name: "Tracing" }));
    expect(tabs.tracing).toHaveLength(1);

    rerender({
      testMappingSeed: seedFor(2, {
        tracing: { mapping: { response: "trace.output" } },
      }),
    });
    expect(tabs.tracing).toHaveLength(2);
    expect(tabs.tracing.at(-1).initialMapping).toEqual({
      response: "trace.output",
    });
    expect(tabs.tracing.at(-1).seedProjectId).toBeNull();
  });

  it("does not remount the open tab when the seed is unchanged", async () => {
    const seed = seedFor(1, SAVED);
    const { rerender } = renderPlayground({ testMappingSeed: seed });
    await userEvent.click(screen.getByRole("tab", { name: "Tracing" }));
    rerender({ testMappingSeed: seed, model: "turing_flash" });
    expect(tabs.tracing).toHaveLength(1);
  });
});

describe("Dataset tab knows which evaluator it tests", () => {
  // The Dataset tab offers the ranked run by these two.
  it.each([
    { evalType: "agent", isComposite: false },
    { evalType: "llm", isComposite: true },
  ])("hands it $evalType, composite $isComposite", async (props) => {
    renderPlayground(props);
    await userEvent.click(screen.getByRole("tab", { name: "Dataset" }));
    expect(tabs.dataset.at(-1)).toMatchObject(props);
  });
});

describe("Save Version reads the test mapping", () => {
  it("returns what the user mapped on both tabs, after leaving them", async () => {
    const { ref } = renderPlayground({ testMappingSeed: seedFor(1, null) });

    await userEvent.click(screen.getByRole("tab", { name: "Tracing" }));
    act(() =>
      tabs.tracing.at(-1).onTestMappingChange({
        mapping: { response: "span.output" },
        projectId: PROJECT,
        rowType: "Span",
      }),
    );
    await userEvent.click(screen.getByRole("tab", { name: "Dataset" }));
    act(() =>
      tabs.dataset.at(-1).onTestMappingChange({
        mapping: { response: "answer" },
      }),
    );
    await userEvent.click(screen.getByRole("tab", { name: "Custom" }));

    expect(ref.current.getTestMapping()).toEqual({
      tracing: {
        mapping: { response: "span.output" },
        project_id: PROJECT,
        row_type: "Span",
      },
      dataset: { mapping: { response: "answer" } },
    });
  });

  it("keeps the saved mapping of a tab the user never opened", async () => {
    const { ref } = renderPlayground({ testMappingSeed: seedFor(1, SAVED) });

    await userEvent.click(screen.getByRole("tab", { name: "Dataset" }));
    act(() =>
      tabs.dataset.at(-1).onTestMappingChange({
        mapping: { response: "reply" },
      }),
    );

    expect(ref.current.getTestMapping()).toEqual({
      tracing: {
        mapping: { response: "span.output", removed: "span.input" },
        project_id: PROJECT,
        row_type: "Trace",
      },
      dataset: { mapping: { response: "reply" } },
    });
  });

  it("hands a cleared Tracing box back to the tab and to the next save", async () => {
    const cleared = { mapping: { response: "" }, project_id: PROJECT };
    const { ref } = renderPlayground({
      testMappingSeed: seedFor(1, { tracing: cleared }),
    });

    await userEvent.click(screen.getByRole("tab", { name: "Tracing" }));
    expect(tabs.tracing.at(-1).initialMapping).toEqual({ response: "" });
    expect(ref.current.getTestMapping()).toEqual({ tracing: cleared });
  });

  it("is null when nothing is mapped and nothing was saved", () => {
    const { ref } = renderPlayground({ testMappingSeed: seedFor(1, null) });
    expect(ref.current.getTestMapping()).toBeNull();
  });

  it("forgets the previous version's edits once another version loads", async () => {
    const { ref, rerender } = renderPlayground({
      testMappingSeed: seedFor(1, null),
    });
    await userEvent.click(screen.getByRole("tab", { name: "Dataset" }));
    act(() =>
      tabs.dataset.at(-1).onTestMappingChange({
        mapping: { response: "answer" },
      }),
    );

    rerender({
      testMappingSeed: seedFor(2, {
        dataset: { mapping: { response: "v2_answer" } },
      }),
    });
    expect(ref.current.getTestMapping()).toEqual({
      dataset: { mapping: { response: "v2_answer" } },
    });
  });
});
