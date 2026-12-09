/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import EvalCreatePage from "./EvalCreatePage";

// On a phone the create form and the Test pane stack in one column, each at
// the full page width; from sm up they keep the resizable side-by-side split.

const state = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  save: vi.fn(),
  navigate: vi.fn(),
}));

// The decision-model catalog is read with a query; this suite renders
// without a QueryClient, so the catalog is mocked empty.
vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post: state.post, get: state.get },
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({}),
  useNavigate: () => state.navigate,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));
vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("../hooks/useEvalDetail", () => ({
  useUpdateEval: () => ({
    mutate: vi.fn(),
    mutateAsync: state.save,
    isPending: false,
  }),
}));
vi.mock("../hooks/useCreateEval", () => ({
  useCreateEval: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useCompositeEval", () => ({
  useCreateCompositeEval: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => [],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("./InstructionEditor", () => ({ default: () => null }));
vi.mock("./LLMPromptEditor", () => ({ default: () => null }));
vi.mock("./ModelSelector", () => ({
  default: () => null,
  FAGI_MODEL_VALUES: new Set(["turing_large"]),
  JEV_MODEL_VALUES: new Set(["jev-latest"]),
}));
vi.mock("./TestPlayground", () => {
  const Playground = React.forwardRef((_props, ref) => (
    <div ref={ref} data-testid="test-playground" />
  ));
  Playground.displayName = "TestPlaygroundMock";
  return { default: Playground };
});
vi.mock("./FewShotExamples", () => ({ default: () => null }));
vi.mock("./CodeEvalEditor", () => ({
  default: () => null,
  PYTHON_CODE_TEMPLATE: "",
}));
vi.mock("./CompositeDetailPanel", () => ({ default: () => null }));
vi.mock("../types/TypedEvalEditor", () => ({ default: () => null }));
vi.mock("../types/typedViews", () => ({ typedTabsOf: () => [] }));
vi.mock("src/sections/projects/MonitorsView/UnsavedChangesDialog", () => ({
  default: () => null,
}));

const desktopMatchMedia = window.matchMedia.getMockImplementation();

// A phone-width screen: only the down-sm query matches.
function mockPhone() {
  window.matchMedia.mockImplementation((query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => {
  state.post.mockResolvedValue({ data: { result: { id: "new-draft" } } });
  state.save.mockResolvedValue({});
});
afterEach(() => {
  cleanup();
  window.matchMedia.mockImplementation(desktopMatchMedia);
});

const mountPage = async () => {
  await act(async () => {
    render(<EvalCreatePage />);
  });
};

// The form's own heading sits in the left pane.
const formHeading = () => screen.getByText("Eval details");

describe("EvalCreatePage layout by width", () => {
  it("stacks the form above a full-width Test pane on a phone", async () => {
    mockPhone();
    await mountPage();

    const form = formHeading();
    const playground = screen.getByTestId("test-playground");

    // No side-by-side split and no drag handle.
    expect(
      screen.queryByRole("button", { name: "Resize panels" }),
    ).not.toBeInTheDocument();
    expect(document.querySelector(".panels-container")).toBeNull();
    expect(playground.closest(".second-panel")).toBeNull();

    // One column: the form first, the Test pane under it.
    const stack = playground.closest("[data-layout='phone-stack']");
    expect(stack).not.toBeNull();
    expect(stack.contains(form)).toBe(true);
    expect(
      form.compareDocumentPosition(playground) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const stackRules = rulesOf(stack).base;
    expect(stackRules.display).toBe("flex");
    expect(stackRules["flex-direction"]).toBe("column");

    // Each pane spans the column; the Test pane drops its side gutter.
    const [leftPane, rightPane] = stack.children;
    expect(leftPane.contains(form)).toBe(true);
    expect(rightPane.contains(playground)).toBe(true);
    [leftPane, rightPane].forEach((pane) => {
      const width = rulesOf(pane).base?.width;
      expect(width === undefined || width === "100%").toBe(true);
    });
    expect(parseFloat(rulesOf(rightPane).base["padding-left"])).toBe(0);
    // The form keeps its small even gutter on both sides.
    const leftRules = rulesOf(leftPane).base;
    expect(leftRules["padding-right"]).toBe(leftRules["padding-left"]);
  });

  it("keeps the resizable split with its handle from sm up", async () => {
    await mountPage();

    const playground = screen.getByTestId("test-playground");
    expect(
      screen.getByRole("button", { name: "Resize panels" }),
    ).toBeInTheDocument();
    expect(document.querySelector("[data-layout='phone-stack']")).toBeNull();

    const first = document.querySelector(".first-panel");
    const second = playground.closest(".second-panel");
    expect(first.contains(formHeading())).toBe(true);
    expect(second).not.toBeNull();
    expect(first.style.width).toBe("55%");
    expect(second.style.width).toBe("45%");
    // The panes keep their spacing(2) gutters at the divider (four times the
    // form's spacing(0.5) outer gutter).
    const leftRules = rulesOf(first.firstElementChild).base;
    const rightRules = rulesOf(second.firstElementChild).base;
    expect(rightRules["padding-left"]).toBe(leftRules["padding-right"]);
    expect(parseFloat(leftRules["padding-right"])).toBe(
      4 * parseFloat(leftRules["padding-left"]),
    );
  });
});
