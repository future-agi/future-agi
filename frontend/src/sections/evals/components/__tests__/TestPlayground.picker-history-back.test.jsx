/* eslint-disable react/prop-types */
import React, { createRef } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  act,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import TestPlayground from "../TestPlayground";
import { loadDatasetPreviewSnapshot } from "../datasetPreviewHistory";

vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return {
    ...actual,
    default: {
      get: vi.fn(),
      post: vi.fn(),
    },
  };
});

vi.mock("src/hooks/use-debounce", () => ({
  useDebounce: (value) => value,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "owner" }),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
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
  default: () => ({
    state: { status: "idle" },
    start: vi.fn(),
    reset: vi.fn(),
  }),
}));

vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: vi.fn() }),
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));

vi.mock("../useMapToVariable", () => ({
  useMapToVariable: () => ({
    renderRowMapAction: () => null,
    mapMenu: null,
    rowHoverSx: {},
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ children }) => <span>{children}</span>,
}));

vi.mock("../EvalResultDisplay", () => ({
  default: ({ result }) => (
    <div data-testid="eval-result-display">
      {result ? `Output: ${result.output} (${result.reason})` : "empty"}
    </div>
  ),
}));

const TEMPLATE_ID = "tpl-picker-123";
const DATASET_ID = "ds-picker-456";
const DATASET_NAME = "Support QA";

function NavWrapper({ children }) {
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <div>
      <span data-testid="current-url">{`${location.pathname}${location.search}`}</span>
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

describe("TestPlayground real dataset picker persistence across Browser Back", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.sessionStorage.clear();

    axios.get.mockImplementation(async (url) => {
      if (url === endpoints.develop.getDatasetDetail(DATASET_ID)) {
        return {
          data: {
            status: true,
            result: {
              column_config: [
                { id: "col-input", name: "input", data_type: "text" },
              ],
              table: [
                {
                  "col-input": {
                    cell_id: "cell-1",
                    cell_value: "How do I reset my password?",
                  },
                },
              ],
              metadata: { total_rows: 1 },
            },
          },
        };
      }
      if (url === endpoints.develop.getJsonColumnSchema(DATASET_ID)) {
        return { data: { status: true, result: {} } };
      }
      return {
        data: {
          status: true,
          result: {
            datasets: [{ id: DATASET_ID, name: DATASET_NAME }],
            total_count: 1,
          },
        },
      };
    });

    axios.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          output: 0.91,
          reason: "Grounded in context",
          runtime: 120,
        },
      },
    });
  });

  it("persists dataset selected from the real picker and restores selection + preview result on Browser Back", async () => {
    const playgroundRef = createRef();
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    // Start WITHOUT initialDatasetId or source=dataset in the URL.
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[`/evals/${TEMPLATE_ID}`]}>
          <Routes>
            <Route
              path="/evals/:id"
              element={
                <NavWrapper>
                  <TestPlayground
                    ref={playgroundRef}
                    templateId={TEMPLATE_ID}
                    variables={["input"]}
                    evalType="llm"
                    model="gpt-4o-mini"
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

    // 1. Switch to the Dataset tab (no datasetId in URL yet).
    fireEvent.click(screen.getByRole("tab", { name: "Dataset" }));
    expect(screen.getByTestId("current-url").textContent).toBe(
      `/evals/${TEMPLATE_ID}?source=dataset`,
    );

    // 2. Open the REAL MUI Autocomplete dataset picker and select "Support QA".
    const pickerInput = await screen.findByPlaceholderText(
      "Choose from dataset list",
    );
    fireEvent.mouseDown(pickerInput);
    const option = await screen.findByRole("option", { name: DATASET_NAME });
    fireEvent.click(option);

    // 3. URL updates with datasetId & datasetName and restored bar shows dataset name.
    await waitFor(() => {
      const current = new URLSearchParams(
        screen.getByTestId("current-url").textContent.split("?")[1] || "",
      );
      expect(current.get("source")).toBe("dataset");
      expect(current.get("datasetId")).toBe(DATASET_ID);
      expect(current.get("datasetName")).toBe(DATASET_NAME);
    });
    expect(screen.getByTestId("dataset-preview-restored-bar")).toHaveTextContent(
      DATASET_NAME,
    );

    // 4. Wait for DatasetTestMode to load rows/columns and become ready, then run preview.
    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        endpoints.develop.getDatasetDetail(DATASET_ID),
        expect.anything(),
      );
    });
    await waitFor(() => {
      expect(playgroundRef.current).toBeTruthy();
    });

    await act(async () => {
      playgroundRef.current.runTest();
    });

    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledTimes(1);
    });

    // 5. Verify preview snapshot was persisted in sessionStorage for the picked dataset.
    await waitFor(() => {
      const snap = loadDatasetPreviewSnapshot(TEMPLATE_ID, DATASET_ID);
      expect(snap).not.toBeNull();
      expect(snap.datasetName).toBe(DATASET_NAME);
      expect(snap.result?.output).toBe(0.91);
      expect(snap.result?.reason).toBe("Grounded in context");
    });

    // 6. Navigate away to another route (unmounts TestPlayground + DatasetTestMode).
    fireEvent.click(screen.getByTestId("go-other-page"));
    expect(await screen.findByTestId("other-route")).toBeInTheDocument();

    // 7. Browser Back restores both the selected dataset AND the completed preview result.
    await act(async () => {
      fireEvent.click(screen.getByTestId("go-back"));
    });

    expect(
      await screen.findByTestId("dataset-preview-restored-bar"),
    ).toHaveTextContent(DATASET_NAME);
    const restoredResult = await screen.findByTestId(
      "dataset-preview-restored-result",
    );
    expect(restoredResult).toHaveTextContent("Output: 0.91");
    expect(restoredResult).toHaveTextContent("Grounded in context");
  });
});
