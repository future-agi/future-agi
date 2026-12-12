import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("react-router-dom", () => ({
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}));
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
  };
});
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: mocks.get },
  endpoints: {
    develop: {
      eval: {
        evalPlayground: "/eval/playground/",
        aiEvalWriter: "/eval/ai-writer/",
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({
    creditError: null,
    handleCreditError: () => false,
    clearCreditError: vi.fn(),
  }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: [], isLoading: false }),
  useSetDefaultVersion: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({
    pollState: null,
    startErrorLocalizerPoll: vi.fn(),
    resetPoll: vi.fn(),
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: vi.fn() }),
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../CodeEditor", () => ({
  default: ({ value, onChange }) => (
    <textarea
      data-testid="custom-json-editor"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));
vi.mock("../DatasetTestMode", () => ({ default: () => null }));
vi.mock("../TracingTestMode", () => ({ default: () => null }));
vi.mock("../SimulationTestMode", () => ({ default: () => null }));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/CreditExhaustionBanner", () => ({
  CreditExhaustionBanner: () => null,
}));

import TestPlayground from "../TestPlayground";

describe("TestPlayground Custom JSON readiness", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("reports not ready and blocks runTest on invalid JSON", async () => {
    const onReadyChange = vi.fn();
    const onTestResult = vi.fn();
    const ref = React.createRef();

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <TestPlayground
          ref={ref}
          templateId="tpl-1"
          evalName="Test Eval"
          instructions="Check {{input}}"
          evalType="llm"
          showVersions={false}
          onReadyChange={onReadyChange}
          onTestResult={onTestResult}
        />
      </QueryClientProvider>,
    );

    const customTab = screen.getByRole("tab", { name: "Custom" });
    fireEvent.click(customTab);

    const editor = await screen.findByTestId("custom-json-editor");
    fireEvent.change(editor, { target: { value: "{invalid json" } });

    await waitFor(() => {
      expect(onReadyChange).toHaveBeenLastCalledWith(false);
    });

    await ref.current.runTest();
    expect(mocks.post).not.toHaveBeenCalled();
    expect(onTestResult).toHaveBeenCalledWith(
      false,
      expect.stringContaining("invalid JSON"),
    );

    fireEvent.change(editor, { target: { value: '{"input": "hello"}' } });
    await waitFor(() => {
      expect(onReadyChange).toHaveBeenLastCalledWith(true);
    });
  });
});
