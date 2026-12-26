/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import TestPlayground from "../TestPlayground";
import {
  clearDatasetPreviewSnapshot,
  saveDatasetPreviewSnapshot,
} from "../datasetPreviewHistory";

vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({
    exhaustionError: null,
    handleError: vi.fn(),
    handleUpgradeClick: vi.fn(),
    handleDismiss: vi.fn(),
  }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: { versions: [] } }),
  useSetDefaultVersion: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: vi.fn() }),
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../DatasetTestMode", () => {
  const MockDataset = React.forwardRef(
    ({ initialDatasetId, onTestResult }, ref) => {
      React.useImperativeHandle(ref, () => ({
        runTest: () =>
          onTestResult?.(true, { output: 0.88, reason: "Consistent" }),
        isReady: true,
      }));
      return (
        <div data-testid="mock-dataset-test-mode">
          <span data-testid="mock-dtm-initial-dataset">
            {initialDatasetId || "none"}
          </span>
          <button
            type="button"
            data-testid="mock-dtm-run"
            onClick={() =>
              onTestResult?.(true, { output: 0.88, reason: "Consistent" })
            }
          >
            Run dataset preview
          </button>
        </div>
      );
    },
  );
  MockDataset.displayName = "MockDatasetTestMode";
  return { default: MockDataset };
});
vi.mock("../TracingTestMode", () => {
  const MockTracing = React.forwardRef(function MockTracing() {
    return null;
  });
  return { default: MockTracing };
});
vi.mock("../SimulationTestMode", () => {
  const MockSimulation = React.forwardRef(function MockSimulation() {
    return null;
  });
  return { default: MockSimulation };
});
vi.mock("../EvalResultDisplay", () => ({
  default: ({ result }) => (
    <div data-testid="restored-eval-result">
      Output: {String(result?.output)} · {result?.reason}
    </div>
  ),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

const TEMPLATE_ID = "eval-123";
const DATASET_ID = "ds-456";

function NavWrapper({ children }) {
  const navigate = useNavigate();
  return (
    <div>
      <button
        type="button"
        data-testid="go-other-page"
        onClick={() => navigate("/other")}
      >
        Leave
      </button>
      <button
        type="button"
        data-testid="go-back"
        onClick={() => navigate(-1)}
      >
        Back
      </button>
      {children}
    </div>
  );
}

const renderWithRouter = (initialUrl) => {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialUrl]}>
        <Routes>
          <Route
            path="/evals/:id"
            element={
              <NavWrapper>
                <TestPlayground
                  templateId={TEMPLATE_ID}
                  variables={["input"]}
                  evalType="llm"
                />
              </NavWrapper>
            }
          />
          <Route
            path="/other"
            element={
              <NavWrapper>
                <div data-testid="other-route">Other page</div>
              </NavWrapper>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

describe("TestPlayground dataset preview history & Browser Back persistence", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.sessionStorage.clear();
  });

  it("preserves dataset selection and completed preview result across route transition and Browser Back", async () => {
    renderWithRouter(
      `/evals/${TEMPLATE_ID}?source=dataset&datasetId=${DATASET_ID}&datasetName=Support+QA`,
    );

    expect(screen.getByTestId("mock-dtm-initial-dataset")).toHaveTextContent(
      DATASET_ID,
    );
    expect(screen.getByTestId("dataset-preview-restored-bar")).toHaveTextContent(
      "Support QA",
    );

    // Complete a dataset preview run so snapshot is persisted.
    fireEvent.click(screen.getByTestId("mock-dtm-run"));

    // Navigate away to another route, then hit Browser Back.
    fireEvent.click(screen.getByTestId("go-other-page"));
    expect(await screen.findByTestId("other-route")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByTestId("go-back"));
    });

    // Dataset selection and completed preview result are both restored.
    expect(
      await screen.findByTestId("mock-dtm-initial-dataset"),
    ).toHaveTextContent(DATASET_ID);
    expect(
      screen.getByTestId("dataset-preview-restored-result"),
    ).toHaveTextContent("Output: 0.88");
    expect(
      screen.getByTestId("dataset-preview-restored-result"),
    ).toHaveTextContent("Consistent");
  });

  it("restores deep link with cached snapshot on reload and shows recoverable notice when cache is empty", async () => {
    saveDatasetPreviewSnapshot(TEMPLATE_ID, DATASET_ID, {
      datasetName: "Deep Link DS",
      result: { output: 0.95, reason: "Cached score" },
    });

    const first = renderWithRouter(
      `/evals/${TEMPLATE_ID}?source=dataset&datasetId=${DATASET_ID}`,
    );
    expect(screen.getByTestId("dataset-preview-restored-bar")).toHaveTextContent(
      "Deep Link DS",
    );
    expect(screen.getByTestId("restored-eval-result")).toHaveTextContent(
      "0.95",
    );

    // Resetting clears snapshot and returns to dataset picker.
    fireEvent.click(screen.getByTestId("dataset-preview-change-dataset"));
    await waitFor(() =>
      expect(screen.getByTestId("mock-dtm-initial-dataset")).toHaveTextContent(
        "none",
      ),
    );
    first.unmount();

    // Fresh deep link with no cached result shows a clear recoverable state.
    clearDatasetPreviewSnapshot(TEMPLATE_ID, DATASET_ID);
    renderWithRouter(
      `/evals/${TEMPLATE_ID}?source=dataset&datasetId=${DATASET_ID}`,
    );
    expect(
      screen.getByTestId("dataset-preview-recoverable-notice"),
    ).toHaveTextContent(/Dataset selection restored from URL/i);
  });
});
