import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const axiosGetMock = vi.fn();
const axiosPostMock = vi.fn();
const enqueueSnackbarMock = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGetMock(...args),
    post: (...args) => axiosPostMock(...args),
  },
  endpoints: {
    develop: {
      eval: {
        getEvalDetail: (id) => `/model-hub/eval-templates/${id}/`,
        createEvalTemplateV2: "/model-hub/eval-templates/",
      },
    },
  },
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useSnackbar: () => ({ enqueueSnackbar: enqueueSnackbarMock }),
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", loading: false }),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    TURING_MODELS: "turing_models",
    AGENT_EVALS: "agent_evals",
    JEV_MODELS: "jev_models",
  },
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));

vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));

vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [], isLoading: false }),
}));

vi.mock("src/sections/evals/hooks/useCreateEval", () => ({
  useCreateEval: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useUpdateEval: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false }),
  usePublishEvalById: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCreateCompositeEval: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => [],
}));

vi.mock("src/sections/evals/components/EvalsListView", () => ({
  default: () => <div data-testid="evals-list-view">Evals List</div>,
}));

vi.mock("src/components/page-header", () => ({
  default: ({ title }) => <h1>{title}</h1>,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="icon" />,
}));

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <div>
      <div>{leftPanel}</div>
      <div>{rightPanel}</div>
    </div>
  ),
}));

vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: ({ value, onChange }) => (
    <textarea
      aria-label="Instructions"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));

vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => <div data-testid="llm-prompt-editor" />,
}));

vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => <div data-testid="few-shot-examples" />,
}));

vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => <div data-testid="code-eval-editor" />,
  PYTHON_CODE_TEMPLATE: "# python template",
}));

vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: () => <div data-testid="output-type-config" />,
}));

vi.mock("src/sections/evals/components/JevOutputConfig", () => ({
  default: () => <div data-testid="jev-output-config" />,
}));

vi.mock("src/sections/evals/components/TestPlayground", () => ({
  default: React.forwardRef(function StubTestPlayground(_props, _ref) {
    return <div data-testid="test-playground" />;
  }),
}));

vi.mock("src/sections/evals/components/CustomTagInput", () => ({
  default: () => <div data-testid="custom-tag-input" />,
}));

vi.mock("src/sections/evals/components/CompositeDetailPanel", () => ({
  default: ({ name, onNameChange, description, onDescriptionChange }) => (
    <div data-testid="composite-detail-panel">
      <input
        aria-label="Composite Name"
        value={name}
        onChange={(e) => onNameChange(e.target.value)}
      />
      <input
        aria-label="Composite Description"
        value={description}
        onChange={(e) => onDescriptionChange(e.target.value)}
      />
    </div>
  ),
}));

vi.mock("src/sections/projects/MonitorsView/UnsavedChangesDialog", () => ({
  default: () => null,
}));

vi.mock("src/hooks/useBeforeUnload", () => ({
  useBeforeUnload: () => {},
}));

import Evals from "../Evals";
import EvalCreatePage from "src/sections/evals/components/EvalCreatePage";

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="current-path">{location.pathname}</div>;
}

function renderRealEvalsDrawer(initialPath) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <HelmetProvider>
        <MemoryRouter initialEntries={[initialPath]}>
          <LocationProbe />
          <Routes>
            <Route path="/dashboard/evaluations" element={<Evals />}>
              <Route index element={null} />
              <Route path="create" element={<EvalCreatePage />} />
              <Route path="create/:draftId" element={<EvalCreatePage />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

describe("Evals right-side drawer dirty-state guard with real EvalCreatePage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axiosPostMock.mockResolvedValue({ data: { result: { id: "draft-new" } } });
  });

  it("closes immediately on Escape when a new EvalCreatePage is clean", async () => {
    renderRealEvalsDrawer("/dashboard/evaluations/create");

    expect(
      await screen.findByPlaceholderText("Eg: Hallucination detector"),
    ).toBeTruthy();

    fireEvent.keyDown(screen.getByRole("presentation"), {
      key: "Escape",
      code: "Escape",
    });

    await waitFor(() => {
      expect(screen.getByTestId("current-path").textContent).toBe(
        "/dashboard/evaluations",
      );
    });
    expect(screen.queryByText("Discard unsaved changes?")).toBeNull();
  });

  it("prompts ConfirmDialog on backdrop/Escape when single eval name is edited", async () => {
    renderRealEvalsDrawer("/dashboard/evaluations/create");

    const nameInput = await screen.findByPlaceholderText(
      "Eg: Hallucination detector",
    );
    fireEvent.change(nameInput, { target: { value: "hallucination_check" } });

    const backdrop = document.querySelector(".MuiBackdrop-root");
    expect(backdrop).toBeTruthy();
    fireEvent.click(backdrop);

    expect(await screen.findByText("Discard unsaved changes?")).toBeTruthy();
    expect(screen.getByTestId("current-path").textContent).toMatch(
      /^\/dashboard\/evaluations\/create/,
    );

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    await waitFor(() => {
      expect(screen.getByTestId("current-path").textContent).toBe(
        "/dashboard/evaluations",
      );
    });
  });

  it("includes compositeName in dirty compare and prompts on Escape when edited", async () => {
    renderRealEvalsDrawer("/dashboard/evaluations/create");

    const compositeTab = await screen.findByRole("tab", { name: "Composite" });
    fireEvent.click(compositeTab);

    const compositeNameInput = await screen.findByLabelText("Composite Name");
    fireEvent.change(compositeNameInput, {
      target: { value: "safety_composite" },
    });

    fireEvent.keyDown(screen.getByRole("presentation"), {
      key: "Escape",
      code: "Escape",
    });

    expect(await screen.findByText("Discard unsaved changes?")).toBeTruthy();
    expect(screen.getByTestId("current-path").textContent).toMatch(
      /^\/dashboard\/evaluations\/create/,
    );
  });

  it("does NOT prompt on an unedited saved draft, and prompts once edited", async () => {
    axiosGetMock.mockResolvedValue({
      data: {
        result: {
          id: "draft-99",
          eval_type: "agent",
          instructions: "Saved draft instructions from server",
          description: "Saved draft description",
          tags: ["red_teaming"],
          config: {},
        },
      },
    });

    const firstRender = renderRealEvalsDrawer(
      "/dashboard/evaluations/create/draft-99",
    );

    const instructionsInput = await screen.findByLabelText("Instructions");
    await waitFor(() => {
      expect(instructionsInput.value).toBe(
        "Saved draft instructions from server",
      );
    });

    // Unedited saved draft must close immediately without prompting
    fireEvent.keyDown(screen.getByRole("presentation"), {
      key: "Escape",
      code: "Escape",
    });

    await waitFor(() => {
      expect(screen.getByTestId("current-path").textContent).toBe(
        "/dashboard/evaluations",
      );
    });
    expect(screen.queryByText("Discard unsaved changes?")).toBeNull();
    firstRender.unmount();

    // Re-open the same saved draft and edit instructions -> must prompt
    renderRealEvalsDrawer("/dashboard/evaluations/create/draft-99");
    const instructionsInput2 = await screen.findByLabelText("Instructions");
    await waitFor(() => {
      expect(instructionsInput2.value).toBe(
        "Saved draft instructions from server",
      );
    });

    fireEvent.change(instructionsInput2, {
      target: { value: "Modified draft instructions" },
    });

    fireEvent.keyDown(screen.getByRole("presentation"), {
      key: "Escape",
      code: "Escape",
    });

    expect(await screen.findByText("Discard unsaved changes?")).toBeTruthy();
  });
});
