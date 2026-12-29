import React, { createRef } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi, beforeEach } from "vitest";
import axios from "src/utils/axios";
import TestPlayground from "../TestPlayground";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    develop: {
      eval: {
        evalPlayground: "/model-hub/eval-playground/",
        aiEvalWriter: "/model-hub/ai-eval-writer/",
      },
    },
  },
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
    enqueueSnackbar: vi.fn(),
  };
});

vi.mock("@monaco-editor/react", () => ({
  default: ({ value, onChange }) => (
    <textarea
      data-testid="custom-json-editor"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));

vi.mock("src/hooks/useCreditExhaustion", () => ({
  useCreditExhaustion: () => ({
    exhaustionError: null,
    handleCreditError: () => false,
    dismissError: vi.fn(),
  }),
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: vi.fn() }),
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));

const theme = createTheme();

describe("TestPlayground invalid JSON guard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("marks Custom tab not ready and refuses to submit when JSON is invalid", async () => {
    const ref = createRef();
    const onReadyChange = vi.fn();
    const onTestResult = vi.fn();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <TestPlayground
              ref={ref}
              templateId="tpl-123"
              requiredKeys={["input"]}
              onReadyChange={onReadyChange}
              onTestResult={onTestResult}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    // Switch to Custom tab
    fireEvent.click(screen.getByRole("tab", { name: "Custom" }));

    const editor = await screen.findByTestId("custom-json-editor");
    fireEvent.change(editor, { target: { value: "{invalid json" } });

    expect(screen.getByText("Invalid JSON")).toBeVisible();
    expect(onReadyChange).toHaveBeenLastCalledWith(false);

    await act(async () => {
      ref.current.runTest("tpl-123");
    });

    expect(axios.post).not.toHaveBeenCalled();
    expect(
      screen.getByText(/Fix invalid JSON input before running the evaluation/i),
    ).toBeVisible();
    expect(onTestResult).toHaveBeenCalledWith(
      false,
      "Fix invalid JSON input before running the evaluation.",
    );

    // Valid JSON restores readiness
    fireEvent.change(editor, { target: { value: '{"input": "hello"}' } });
    expect(screen.queryByText("Invalid JSON")).toBeNull();
    expect(onReadyChange).toHaveBeenLastCalledWith(true);
  });
});
