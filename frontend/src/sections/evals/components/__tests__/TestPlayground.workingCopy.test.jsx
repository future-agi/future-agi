/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import TestPlayground from "../TestPlayground";
import EvalResultDisplay from "../EvalResultDisplay";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({}),
  useSetDefaultVersion: () => ({}),
}));
const executeComposite = vi.hoisted(() => vi.fn());
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: executeComposite }),
  useExecuteCompositeEvalAdhoc: () => ({}),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({ handleError: vi.fn() }),
}));
vi.mock("../CodeEditor", () => ({ default: () => null }));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ErrorLocalizeCard", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-audio/AudioErrorCard", () => ({
  default: () => null,
}));
vi.mock("src/components/inline-audio/inline-row-audio", () => ({
  InlineAudio: () => null,
}));
vi.mock("../CompositeResultView", () => ({ default: () => null }));

vi.mock("../DatasetTestMode", async () => ({
  default: (await import("react")).forwardRef(function DatasetPreview({
    useWorkingCopy,
  }) {
    return (
      <output data-testid="source-working-copy">
        {String(Boolean(useWorkingCopy))}
      </output>
    );
  }),
}));
vi.mock("../TracingTestMode", async () => ({
  default: (await import("react")).forwardRef(function TracingPreview({
    useWorkingCopy,
  }) {
    return (
      <output data-testid="source-working-copy">
        {String(Boolean(useWorkingCopy))}
      </output>
    );
  }),
}));
vi.mock("../SimulationTestMode", async () => ({
  default: (await import("react")).forwardRef(function SimulationPreview({
    useWorkingCopy,
  }) {
    return (
      <output data-testid="source-working-copy">
        {String(Boolean(useWorkingCopy))}
      </output>
    );
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  axios.post.mockResolvedValue({
    data: {
      status: true,
      result: {
        output: "Passed",
        reason: "Looks good",
        output_type: "Pass/Fail",
        ran_working_copy: true,
      },
    },
  });
});

describe("TestPlayground working copy flag", () => {
  it("sends use_working_copy: true and renders the working copy indicator", async () => {
    const ref = React.createRef();
    render(
      <TestPlayground
        ref={ref}
        templateId="eval-1"
        evalType="llm"
        model="turing_large"
        instructions="Check {{input}}"
        useWorkingCopy
      />,
    );

    await act(async () => {
      ref.current.runTest();
    });

    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.develop.eval.evalPlayground,
      expect.objectContaining({
        template_id: "eval-1",
        use_working_copy: true,
      }),
    );
    expect(await screen.findByTestId("working-copy-badge")).toHaveTextContent(
      "Working copy",
    );
  });

  it("omits use_working_copy by default for non-editor callers", async () => {
    axios.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          output: "Passed",
          reason: "Saved V1",
          output_type: "Pass/Fail",
          ran_working_copy: false,
        },
      },
    });
    const ref = React.createRef();
    render(
      <TestPlayground
        ref={ref}
        templateId="eval-1"
        evalType="llm"
        model="turing_large"
        instructions="Check {{input}}"
      />,
    );

    await act(async () => {
      ref.current.runTest();
    });

    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("use_working_copy");
    expect(screen.queryByTestId("working-copy-badge")).not.toBeInTheDocument();
  });

  it.each(["Dataset", "Tracing", "Simulation"])(
    "forwards useWorkingCopy to %s test mode",
    async (source) => {
      render(
        <TestPlayground
          templateId="eval-1"
          evalType="llm"
          model="turing_large"
          useWorkingCopy
        />,
      );
      await userEvent.click(screen.getByRole("tab", { name: source }));
      expect(screen.getByTestId("source-working-copy")).toHaveTextContent(
        "true",
      );
    },
  );
});

describe("TestPlayground composite result", () => {
  const refused = {
    status: "failed",
    error: "BUDGET_PAUSED",
    reason: "Code Evals: usage is paused",
  };

  it.each([
    ["every child was refused", [refused, refused], [false, refused.reason]],
    [
      "every child failed without a reason",
      [{ status: "failed", error: "Boom" }],
      [false, "No evaluation of this composite completed."],
    ],
    [
      "one child completed",
      [refused, { status: "completed" }],
      [true, expect.objectContaining({ compositeResult: expect.anything() })],
    ],
  ])("reports it when %s", async (_, children, reported) => {
    executeComposite.mockResolvedValue({
      children,
      total_children: children.length,
      completed_children: children.filter((c) => c.status === "completed")
        .length,
    });
    const onTestResult = vi.fn();
    const ref = React.createRef();
    render(
      <TestPlayground
        ref={ref}
        templateId="eval-1"
        evalType="llm"
        isComposite
        onTestResult={onTestResult}
      />,
    );

    await act(async () => {
      ref.current.runTest();
    });

    await waitFor(() => expect(onTestResult).toHaveBeenCalledTimes(1));
    expect(onTestResult).toHaveBeenCalledWith(...reported);
  });
});

describe("EvalResultDisplay working copy badge", () => {
  it("shows the Working copy badge only when ran_working_copy is true", () => {
    const { rerender } = render(
      <EvalResultDisplay
        result={{
          output: "Passed",
          reason: "Draft prompt matched",
          output_type: "Pass/Fail",
          ran_working_copy: true,
        }}
      />,
    );
    expect(screen.getByTestId("working-copy-badge")).toHaveTextContent(
      "Working copy",
    );

    rerender(
      <EvalResultDisplay
        result={{
          output: "Passed",
          reason: "Saved V1 matched",
          output_type: "Pass/Fail",
          ran_working_copy: false,
        }}
      />,
    );
    expect(screen.queryByTestId("working-copy-badge")).not.toBeInTheDocument();
  });
});
